"""Provider-agnostic cloud API request shape, service-tier handling and dollar accounting, shared by every call site.

Stdlib only: it is imported from the Graphiti venv and `python -I` alike.

Rates are expressed in $ per million tokens. Each token is billed at one rate: plain input, cached read, or cache
write. Flex and Batch tiers halve standard rates on official endpoints. Additional or updated model rate tables may be
supplied via `llm.rates` in `config/wary.yaml` or `WARY_MODEL_RATES_JSON`.
"""
from contextlib import contextmanager
import io
import json
import math
import os
from pathlib import Path
import re
import sys
import time
import urllib.error
import urllib.request
from urllib.parse import urlsplit
if not __package__:
    import sys as _sys
    from pathlib import Path as _Path
    _pkg_parent = str(_Path(__file__).resolve().parents[2])
    if _pkg_parent not in _sys.path:
        _sys.path.insert(0, _pkg_parent)
from wary.extract import concurrent_budget
from wary.intake import holds, owner


LOCAL_TIMEOUT = 1800
LOCAL_CONTEXT_WINDOW = 131072
OPENAI_URL = 'https://api.openai.com/v1'


def is_openai_reasoning_model(model: str | None) -> bool:
    return bool(model and re.match(r'^(?:o[134](?:$|-)|gpt-[56](?:$|[.-]))', model.strip(), re.IGNORECASE))


def local_chat_url(model: str | None = None) -> str:
    return f'{owner.local_llm_api_base(model)}/chat/completions'


class _NoLocalRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _local_open(request, timeout):
    base = urlsplit(request.full_url)
    origin = owner._normalize_loopback_base(request.full_url, strict=True)
    if origin != f'{base.scheme}://{base.netloc}':
        raise NotSentError('Local inference requires its explicitly configured loopback origin')
    return urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoLocalRedirect()).open(request, timeout=timeout)


def provider_api_url(provider=None) -> str:
    """Resolve the named provider's OpenAI-compatible API base."""
    active = provider or owner.active_provider()
    if owner.is_seat_provider(active):
        raise NotSentError(f'The signed-in CLI seat ({active}) has no model API URL')
    settings = owner.provider_config(provider)
    supplied = owner.env('API_URL') or os.environ.get('OPENAI_API_URL') or settings.get('api_url')
    return normalize_api_url(supplied or OPENAI_URL)


def normalize_api_url(raw: str) -> str:
    raw = str(raw).strip()
    parsed = urlsplit(raw)
    if (parsed.scheme not in ('http', 'https') or not parsed.hostname or parsed.username or parsed.password
            or parsed.query or parsed.fragment):
        raise NotSentError('Invalid inference API URL')
    path = (parsed.path.rstrip('/')
            .removesuffix('/chat/completions')
            .removesuffix('/responses')
            .removesuffix('/decisions'))
    return f'{parsed.scheme}://{parsed.netloc}{path or "/v1"}'


def _origin(url):
    parsed = urlsplit(url)
    return parsed.scheme, parsed.hostname, parsed.port or (443 if parsed.scheme == 'https' else 80)


def _official(url: str) -> bool:
    return _origin(url) == _origin(OPENAI_URL)


def official_responses(provider=None) -> bool:
    if owner.is_seat_provider(provider or owner.active_provider()):
        return False
    url = provider_api_url(provider)
    return _official(url) and owner.provider_config(provider).get('protocol') != 'chat_completions'


def inference_credential(key='', provider=None, url=None, settings=None, *, use_env=True) -> str:
    """Resolve a credential associated with this endpoint, guarding the OpenAI credential."""
    settings = owner.provider_config(provider) if settings is None else settings
    url = url or provider_api_url(provider)
    official = _official(url)
    official_key = (owner.secret('OPENAI_API_KEY') or '').strip()
    override = owner.env('API_KEY') if use_env else None
    configured_env = str((owner.env('API_KEY_ENV') if use_env else None) or settings.get('api_key_env') or '').strip()
    selected = str(key or override or (owner.secret(configured_env) if configured_env else '')
                   or settings.get('api_key') or (official_key if official else '') or '').strip()
    if not key and not override:
        configured_url = settings.get('api_url')
        if configured_url and _origin(configured_url) != _origin(url):
            raise ValueError('Inference endpoint differs from configured credential origin')
    if not official:
        if not key and not override:
            if configured_env == 'OPENAI_API_KEY':
                raise ValueError('A non-OpenAI endpoint requires an endpoint-specific credential')
        if selected and selected == official_key:
            raise ValueError('A non-OpenAI endpoint requires an endpoint-specific credential')
    if not selected:
        raise ValueError('Set an inference credential with api_key_env, WARY_API_KEY, or --api-key')
    return selected


def local_enabled(model=None, *, provider=None, profile=None) -> bool:
    selected = provider or owner.active_provider(profile)
    if owner.is_seat_provider(selected):
        return False
    if (model and model == owner.env('QUALIFIED_EXTRACTION_MODEL') and selected
            and selected == owner.env('QUALIFIED_EXTRACTION_PROVIDER')):
        # The same served model ID can exist on a local server and at an API provider.
        return owner.provider_is_local(selected)
    if selected == 'local':
        return True
    override = None if selected == 'antigravity' else owner.env('API_URL') or os.environ.get('OPENAI_API_URL')
    if override:
        if owner._normalize_loopback_base(override):
            return True
        selected = selected or 'openai'  # A custom hosted URL is also an explicit route.
    elif selected != 'antigravity' and owner.provider_is_local(selected):
        return True
    model = str(model or '').strip()
    if not model:
        return False
    if model == owner.local_llm_model():
        return True
    providers = owner.llm_config().get('providers') or {}
    if any(owner.provider_is_local(name) and model in owner.local_model_aliases(name) for name in providers):
        return True
    return not selected and model.lower().endswith('-local')


def check_route(model, *, provider=None, profile=None):
    """A graph profile chooses embedding space; only an explicit provider permits mixed extraction."""
    selected = provider or owner.active_provider(profile)
    if owner.is_seat_provider(selected):
        return selected
    configured = owner.llm_config().get('providers') or {}
    if (selected and selected not in ('local', 'openai', 'antigravity') and selected not in configured
            and not (owner.env('API_URL') or os.environ.get('OPENAI_API_URL'))):
        raise NotSentError(f'Unknown extraction provider: {selected}')
    if local_enabled(model, provider=selected, profile=profile):
        return 'local'
    if antigravity_enabled(model, provider=selected, profile=profile):
        return 'antigravity'
    selected = selected or 'openai'
    if selected != 'openai' and provider_api_url(selected) == OPENAI_URL and not owner.provider_config(selected).get('api_url'):
        raise NotSentError(f'Configure an API URL for extraction provider {selected!r}')
    return selected


def model_destination(model):
    """Name the selected transport in a model receipt."""
    route = check_route(model)
    if owner.is_seat_provider(route):
        return route
    return local_chat_url(model) if route == 'local' else provider_api_url(route)


def _gpu():
    from wary.extract import gpu
    return gpu


def _agy():
    try:
        return owner.load_optional_extension('antigravity_call')
    except ImportError as exc:
        raise RuntimeError('antigravity_call module is not installed') from exc


def _antigravity_adapter_installed() -> bool:
    return (Path(__file__).with_name('antigravity_call.py').is_file()
            or bool((_ext := owner.optional_extension_path('antigravity_call.py')) and _ext.is_file()))


def antigravity_enabled(model=None, *, provider=None, profile=None) -> bool:
    if local_enabled(model, provider=provider, profile=profile):
        return False
    provider = provider or owner.active_provider(profile)
    installed = _antigravity_adapter_installed()
    if provider == 'antigravity' and not installed:
        raise NotSentError('Antigravity inference is unavailable in this installation. '
                           'Select a supported extraction provider and model.')
    return provider == 'antigravity' or (
        installed and not provider and not (owner.env('API_URL') or os.environ.get('OPENAI_API_URL'))
        and str(model or '').strip().lower().startswith('agy-'))


DEFAULT_MODEL = owner.DEFAULT_API_MODEL
MODEL = owner.env('DEFAULT_API_MODEL', DEFAULT_MODEL)
RATES = dict(input=1.00, cached=0.05, write=1.00, output=5.00)
MODEL_RATES = {
    'gpt-6-luna': dict(input=0.10, cached=0.01, write=0.10, output=0.50),
    'gpt-6.1-terra': dict(input=1.00, cached=0.05, write=1.00, output=5.00),
    'gpt-6.1-sol': dict(input=2.00, cached=0.10, write=2.00, output=10.00),
    'gpt-6.2-sol': dict(input=2.00, cached=0.10, write=2.00, output=10.00),
    'gpt-6.3-astra': dict(input=8.00, cached=0.40, write=8.00, output=40.00),
    'gpt-4.1': dict(input=2.00, cached=0.50, write=2.00, output=8.00),
    'gpt-4.1-mini': dict(input=0.40, cached=0.10, write=0.40, output=1.60),
    'gpt-4.1-nano': dict(input=0.10, cached=0.025, write=0.10, output=0.40),
    'gemini-decision-1': dict(input=0.10, cached=0.10, write=0.10, output=0.0),
    'gemini-decision-2': dict(input=0.10, cached=0.10, write=0.10, output=0.0),
}
LONG_CONTEXT = 272000
FLEX = 0.5
HALF = ('flex', 'batch')  # tiers billed at half: flex responses, and Batch API calls
BREAKPOINT = {'mode': 'explicit'}


# Full price is not paid by default: flex waits and retries flex_unavailable 429s unchanged. A flex_unavailable 429
# is uncharged, so the identical flex request waits and goes again; it is never resent without service_tier unless
# standard tier is explicitly enabled. Batch API calls are billed at the same half rate and do not come through here.
FLEX_WAIT_FIRST, FLEX_WAIT_MOST = 60, 1800  # seconds: the first pause, doubling to at most half an hour
FLEX_WAIT_HOURS = 12  # how long one request waits for flex before it raises; WARY_FLEX_WAIT_HOURS overrides


class NotSent(BaseException):
    """Refused before the request left this machine: nothing was sent or billed (2026-11-02). A checkpointed caller
    returns its attempt to prepared instead of treating it as a possibly-sent call."""


class NotSentExit(NotSent, SystemExit):
    """A budget cap refused the call (concurrent_budget raises SystemExit)."""


class NotSentError(NotSent, RuntimeError):
    """The reservation file refused the call (limits changed; reconcile with concurrent_budget.py raise)."""


NOT_SENT = (NotSent, holds.NightlyGateClosed)


def schema_failure(data: dict) -> str | None:
    """Why the provider's retained reply could not be used as structured output."""
    if (data.get('incomplete_details') or {}).get('reason') == 'schema_validation_failed':
        return data.get('message') or 'Provider reply failed JSON schema validation'
    return None


def _rates_for(model: str, provider=None, *, fallback=None) -> dict:
    settings = owner.provider_config(provider)
    model_rates = json.loads(owner.env('MODEL_RATES_JSON') or '{}')
    if not isinstance(model_rates, dict):
        raise ValueError('WARY_MODEL_RATES_JSON must map model identifiers to rate settings')
    yaml_rates = settings.get('rates') or {}
    models = settings.get('models') or {}
    model_settings = (models.get(model) or {}) if isinstance(models, dict) else {}
    defaults = (owner.env('DEFAULT_INPUT_RATE'), owner.env('DEFAULT_OUTPUT_RATE'))
    if model in model_rates:
        values = model_rates[model]
    elif model in yaml_rates:
        values = yaml_rates[model]
    elif isinstance(model_settings, dict) and 'rates' in model_settings:
        values = model_settings['rates']
    elif any(defaults):
        values = dict(input=defaults[0], output=defaults[1])
    else:
        values = fallback if fallback is not None else MODEL_RATES.get(model)
    if values is None:
        raise ValueError(f'No billable rates configured for {model!r}. Set llm.rates, WARY_MODEL_RATES_JSON, '
                         'or WARY_DEFAULT_INPUT_RATE and WARY_DEFAULT_OUTPUT_RATE.')
    if not isinstance(values, dict):
        raise ValueError(f'Expected a rate mapping for {model!r}')
    rates = {}
    for field in ('input', 'output', 'cached', 'write'):
        value = values.get(field, rates.get('input') if field in ('cached', 'write') else None)
        try:
            rate = float(value) if not isinstance(value, bool) else math.nan
        except (TypeError, ValueError):
            rate = math.nan
        if not math.isfinite(rate) or rate < 0:
            raise ValueError(f'Invalid {field} rate for {model!r}')
        rates[field] = rate
    return rates


_NON_FLEX_MODEL_PREFIXES = ('gpt-4.1', 'gpt-4o')


def _configured_service_tier(route: str | None = None) -> str | None:
    settings = owner.provider_config(route)
    raw = str(settings.get('service_tier') or '').strip().lower()
    return raw or None


def standard_tier_allowed(route: str | None = None) -> bool:
    if owner.env('ALLOW_STANDARD_TIER') == '1':
        return True
    configured = _configured_service_tier(route)
    env_tier = (owner.env('SERVICE_TIER') or '').strip().lower()
    return not env_tier and configured in ('standard', 'auto', 'default')


def tier_wanted(route: str | None = None):
    """Flex by default unless provider config sets service_tier: standard or WARY_ALLOW_STANDARD_TIER == '1'."""
    allow_standard = standard_tier_allowed(route)
    raw_tier = owner.env('SERVICE_TIER')
    configured = _configured_service_tier(route)
    default_tier = (configured if configured in ('standard', 'auto', 'default', 'flex')
                    else ('standard' if allow_standard else 'flex'))
    tier = (raw_tier or default_tier).lower()
    if tier != 'flex' and not (allow_standard and tier in ('standard', 'auto', 'default')):
        raise SystemExit(f'SERVICE_TIER={tier} refused: full-priced calls require WARY_ALLOW_STANDARD_TIER=1')
    return tier


def _uses_explicit_cache(model: str | None, route: str) -> bool:
    if not model or route in ('local', 'antigravity', *owner.SEAT_PROVIDERS) or not official_responses(route):
        return False
    settings = owner.provider_config(route)
    mode = str(settings.get('prompt_cache_mode') or '').strip().lower()
    if mode == 'explicit':
        return True
    if mode in ('off', 'auto'):
        return False
    try:
        rates = _rates_for(model, route)
        return rates['write'] > rates['input']
    except ValueError:
        return False


def uses_explicit_cache(model: str | None, provider: str | None = None) -> bool:
    """Return True when the active route benefits from explicit prompt-cache breakpoints."""
    route = check_route(model, provider=provider)
    return _uses_explicit_cache(model, route)


def with_cache(body, fixed, varying, *, parts=None):
    """Explicit prompt caching: `fixed` (identical across calls of a prompt) is the cached prefix, `varying` is billed
    plain. fixed + varying is the text the model reads; only the shape of the request differs. Other models keep the
    plain string (or keep `instructions` when the caller set it)."""
    model = body.get('model')
    route = check_route(model)
    if not _uses_explicit_cache(model, route):
        if parts:
            body['input'] = [{'role': 'user', 'content': [{'type': 'input_text', 'text': fixed + varying}, *parts]}]
        else:
            body['input'] = fixed + varying
        return body
    body.pop('instructions', None)
    content = [
        {'type': 'input_text', 'text': fixed, 'prompt_cache_breakpoint': dict(BREAKPOINT)},
        {'type': 'input_text', 'text': varying},
    ]
    if parts:
        content.extend(parts)
    body['input'] = [{'role': 'user', 'content': content}]
    body['prompt_cache_options'] = {'mode': 'explicit'}
    return body


def input_text(body):
    """The text the model reads, whichever shape `input` has."""
    value = body['input']
    if isinstance(value, str):
        return value
    return ''.join(c.get('text', '') for m in value for c in (m['content'] if isinstance(m.get('content'), list)
                                                              else [dict(text=m.get('content') or '')]))


def input_chars(body):
    return len(input_text(body))


def price_multiplier(model=None, *, provider=None):
    route = check_route(model, provider=provider)
    return FLEX if route not in ('local', 'antigravity', *owner.SEAT_PROVIDERS) and official_responses(route) and tier_wanted(route) == 'flex' else 1.0


def ceiling(chars, max_output, chars_per_token=3.0, model=MODEL, *, provider=None):
    """Conservative preflight: every input token at the write rate, standard tier, output at the cap."""
    route = check_route(model, provider=provider)
    if route in ('local', 'antigravity', *owner.SEAT_PROVIDERS):
        return 0.0
    rates = _rates_for(model, route)
    tokens = chars / chars_per_token
    long = tokens > LONG_CONTEXT and official_responses(route) and model in MODEL_RATES
    return (tokens * max(rates['input'], rates['write'], rates['cached']) * (2 if long else 1)
            + max_output * rates['output'] * (1.5 if long else 1)) / 1e6


def refusal(rows, ceiling, limits):
    """Why a call may not be sent under `limits` (dollars, calls) given the ledger rows so far, or None. The message names
    the cap that fired: the first nightly (2026-10-24) stopped at the 500-call default at $4.77 and was reported as the
    $10 cap because both printed the same words."""
    spent = sum(r['dollars'] for r in rows)
    if len(rows) >= limits['calls']:
        return f"budget: refused before sending: call cap ({len(rows)} ledger rows, limit {limits['calls']}; ${spent:.2f} spent)"
    if spent + ceiling > limits['dollars']:
        return (f"budget: refused before sending: dollar cap (${spent:.2f} spent + ${ceiling:.2f} ceiling > "
                f"${limits['dollars']:.2f})")
    return None


def split(usage):
    u = usage or {}
    d = u.get('input_tokens_details') or {}
    cached, wrote = d.get('cached_tokens') or 0, d.get('cache_write_tokens') or 0
    total = (u.get('input_tokens') if u.get('input_tokens') is not None else
             u.get('total_input_tokens') if u.get('total_input_tokens') is not None else
             u.get('inputTokens') or 0)
    output = (u.get('output_tokens') if u.get('output_tokens') is not None else
              u.get('total_output_tokens') if u.get('total_output_tokens') is not None else
              u.get('outputTokens') or 0)
    return dict(plain=max(total - cached - wrote, 0), cached=cached, write=wrote, output=output)


def cost(usage, tier=None, model=MODEL, *, provider=None):
    """plain x input + cached x read + writes x write + output x output; halved when the tier was flex or batch."""
    route = check_route(model, provider=provider)
    if route in ('local', 'antigravity', *owner.SEAT_PROVIDERS):
        return 0.0
    s = split(usage)
    rates = _rates_for(model, route)
    official = official_responses(route)
    long = official and model in MODEL_RATES and (usage or {}).get('input_tokens', 0) > LONG_CONTEXT
    dollars = ((s['plain'] * rates['input'] + s['cached'] * rates['cached'] + s['write'] * rates['write'])
               * (2 if long else 1) + s['output'] * rates['output'] * (1.5 if long else 1)) / 1e6
    return dollars * FLEX if official and tier in HALF else dollars


def _local_context_window(base_url: str, *, model: str | None = None,
                          api_key: str | None = None, require_native: bool = False) -> int:
    fallback = owner.local_context_size(LOCAL_CONTEXT_WINDOW, model=model)
    req = urllib.request.Request(f'{base_url.rstrip("/")}/props',
                                 headers={'Authorization': f'Bearer {api_key if api_key is not None else owner.local_llm_api_key(model)}'})
    try:
        with _local_open(req, timeout=10) as r:
            props = json.load(r)
        n_ctx = (props.get('default_generation_settings') or {}).get('n_ctx')
        if require_native and (type(n_ctx) is not int or n_ctx < 1):
            raise ValueError('Native local context size is unavailable')
        return int(n_ctx) if n_ctx else fallback
    except Exception:
        if require_native:
            raise
        return fallback


def _local_preflight_tokens(base_url: str, messages: list[dict], max_tokens: int, ctx_window: int,
                            *, model: str | None = None, template_body: dict | None = None,
                            api_key: str | None = None) -> int:
    base = base_url.rstrip('/')
    headers = {'Authorization': f'Bearer {api_key if api_key is not None else owner.local_llm_api_key(model)}', 'Content-Type': 'application/json'}
    template = {'messages': messages} if template_body is None else dict(template_body)
    tmpl_req = urllib.request.Request(f'{base}/apply-template', data=json.dumps(template).encode('utf-8'),
                                      headers=headers)
    with _local_open(tmpl_req, timeout=30) as r:
        prompt = json.load(r).get('prompt')
    if not isinstance(prompt, str):
        raise ValueError('Local tokenizer returned no rendered prompt')
    token_body = {'content': prompt, 'add_special': False, 'with_pieces': False}
    if template_body is not None:
        token_body['parse_special'] = True
    tok_req = urllib.request.Request(f'{base}/tokenize',
                                     data=json.dumps(token_body).encode('utf-8'),
                                     headers=headers)
    with _local_open(tok_req, timeout=30) as r:
        tokens = json.load(r).get('tokens')
    if not isinstance(tokens, list):
        raise ValueError('Local tokenizer returned no token list')
    prompt_tokens = len(tokens)
    _check_local_context(prompt_tokens, max_tokens, ctx_window)
    return prompt_tokens


class LocalContextLimit(ValueError):
    """A measured request plus its explicit generation reserve cannot fit."""

    def __init__(self, prompt_tokens: int, max_tokens: int, ctx_window: int):
        self.prompt_tokens, self.max_tokens, self.context_window = prompt_tokens, max_tokens, ctx_window
        super().__init__(f'Local request ({prompt_tokens} prompt + {max_tokens} max_tokens = {prompt_tokens + max_tokens}) '
                         f'exceeds context window {ctx_window}')


def _check_local_context(prompt_tokens: int, max_tokens: int, ctx_window: int):
    if prompt_tokens + max_tokens > ctx_window:
        raise LocalContextLimit(prompt_tokens, max_tokens, ctx_window)


def preflight_local_body(base_url: str, body: dict, *, api_key: str | None = None) -> dict:
    """Measure a caller's complete final template without dispatching inference.

    Unlike compatibility callers, this path requires the native server's actual
    context size and tokenizer. It never substitutes an estimated/larger budget.
    The caller retains its existing output budget and streaming transport.
    """
    origin = owner._normalize_loopback_base(base_url, strict=True)
    messages, maximum = body.get('messages'), body.get('max_tokens')
    if not isinstance(messages, list) or type(maximum) is not int or maximum < 1:
        raise ValueError('Native local preflight requires messages and an explicit positive output budget')
    model = body.get('model')
    window = _local_context_window(origin, model=model, api_key=api_key, require_native=True)
    count = _local_preflight_tokens(origin, messages, maximum, window, model=model,
                                    template_body=body, api_key=api_key)
    return dict(prompt_tokens=count, max_tokens=maximum, context_window=window, measured=True)


def estimate_chat_tokens(messages: list[dict]) -> int:
    """Estimate at two bytes/token plus a template allowance per message."""
    return sum(len(json.dumps(message, ensure_ascii=False).encode('utf-8')) // 2 + 32 for message in messages)


@contextmanager
def _zero_cost_reservation(body, *, refusal=None):
    """Count a zero-dollar inference before dispatch. A transport failure still consumes its call slot."""
    try:
        token = concurrent_budget.reserve(0.0, body)
    except holds.NightlyGateClosed:
        raise
    except (SystemExit, Exception) as exc:
        if refusal is not None:
            raise refusal(str(exc)) from None
        if isinstance(exc, SystemExit):
            raise NotSentExit(exc.code) from None
        if isinstance(exc, RuntimeError):
            raise NotSentError(str(exc)) from None
        raise
    try:
        yield
    except BaseException as exc:
        try:
            concurrent_budget.settle(token, 0.0, status='uncharged',
                                     note=f'{type(exc).__name__}: {str(exc)[:200]}')
        except Exception:
            pass  # Keep the transport failure. A failed settlement remains reserved for reconciliation.
        raise
    else:
        concurrent_budget.settle(token, 0.0, status='settled')


LOCAL_REASONING_ANTI_LOOP = dict(temperature=0.1, presence_penalty=0.2, repeat_penalty=1.08)


_LOOPBACK_PLACEHOLDER_KEYS = frozenset({
    'local', 'local-test', 'local-loopback', 'lm-studio', 'ollama',
    'no-key', 'not-needed', 'none', 'dummy', 'test', 'unused', 'EMPTY',
})


def is_real_transport_secret(key: str | None, url: str | None = None) -> bool:
    """Return True when `key` looks like a real secret credential rather than a loopback placeholder."""
    text = str(key or '').strip()
    if not text:
        return False
    low = text.lower()
    if low == owner.DEFAULT_LOCAL_API_KEY.lower() or low in _LOOPBACK_PLACEHOLDER_KEYS or text in _LOOPBACK_PLACEHOLDER_KEYS:
        return False
    if url and owner._normalize_loopback_base(url):
        # Short loopback dummy strings (e.g. 'local', 'dev-key') are not external credentials.
        if len(text) < 16:
            return False
    return True


def apply_local_reasoning_guard(body: dict, *, include_llama_extras: bool = True) -> dict:
    """Prevent greedy temp=0 infinite `<think>` repetition loops on local llama.cpp reasoning models.

    Only activates when `reasoning_effort` is explicitly enabled (non-empty and not `'none'`).
    Lifts greedy `temperature=0` to `0.1` and adds mild presence/repeat penalties unless caller already set them.
    """
    effort = str(body.get('reasoning_effort') or '').strip().lower()
    if not effort or effort == 'none':
        return body
    temp = body.get('temperature')
    if temp is None or float(temp) == 0.0:
        body['temperature'] = LOCAL_REASONING_ANTI_LOOP['temperature']
    body.setdefault('presence_penalty', LOCAL_REASONING_ANTI_LOOP['presence_penalty'])
    if include_llama_extras:
        body.setdefault('repeat_penalty', LOCAL_REASONING_ANTI_LOOP['repeat_penalty'])
    return body


def post_local_body(url: str, body: dict, *, timeout: float | None, budget_body: dict | None = None) -> dict:
    """Send one caller-shaped llama-server request under the shared call cap."""
    body = apply_local_reasoning_guard(dict(body))
    request = urllib.request.Request(url, data=json.dumps(body, ensure_ascii=False).encode('utf-8'),
                                     headers={'Authorization': f'Bearer {owner.local_llm_api_key(body.get("model"))}',
                                              'Content-Type': 'application/json'})
    # The strict text guard understands the Responses field name for the same text-message array.
    with _zero_cost_reservation(budget_body if budget_body is not None else dict(body, input=body['messages'])):
        with _local_open(request, timeout=timeout) as response:
            return json.load(response)


def post_local_chat(messages: list[dict], max_tokens: int, *, model: str, schema: dict | None = None,
                    schema_name: str = 'response', temperature: float = 0,
                    reasoning_effort: str | None = None,
                    timeout: float | None = None, budget_body: dict | None = None,
                    response_format: dict | None = None) -> tuple[dict, dict, dict]:
    """POST under gpu.owner(), using native token preflight when the server provides it."""
    chat_body = dict(model=model, temperature=temperature, max_tokens=max_tokens, messages=messages)
    effort = reasoning_effort or owner.local_reasoning_effort(model)
    if effort:
        chat_body['reasoning_effort'] = effort
    apply_local_reasoning_guard(chat_body)
    if response_format is not None:
        chat_body['response_format'] = response_format
    elif schema is not None:
        chat_body['response_format'] = dict(type='json_schema',
                                            json_schema=dict(name=schema_name, strict=True, schema=schema))
    url = local_chat_url(model)
    base_url = owner._normalize_loopback_base(url, strict=True)
    settings = owner.provider_config(owner._local_provider_name(model))
    timeout = timeout if timeout is not None else float(owner.env('API_TIMEOUT') or settings.get('timeout') or LOCAL_TIMEOUT)
    preflight = settings.get('preflight', 'auto')
    if preflight not in ('auto', 'llama_cpp', 'estimate'):
        raise NotSentError('Local preflight must be auto, llama_cpp, or estimate')
    with _gpu().inference_owner(owner.local_llm_api_base(model), f'local-llm:{model}', wait=None):
        ctx_window = owner.local_context_size(LOCAL_CONTEXT_WINDOW, model=model)
        prompt_tokens = None
        if preflight != 'estimate':
            ctx_window = _local_context_window(base_url, model=model)
            try:
                prompt_tokens = _local_preflight_tokens(base_url, messages, max_tokens, ctx_window, model=model)
            except urllib.error.HTTPError as exc:
                if preflight != 'auto' or exc.code not in (404, 405, 501):
                    raise
                exc.close()
        measured = prompt_tokens is not None
        if not measured:
            # Compat servers do not expose llama.cpp tokenization endpoints.
            # Count text at two bytes/token plus a template allowance per message.
            prompt_tokens = estimate_chat_tokens(messages)
            _check_local_context(prompt_tokens, max_tokens, ctx_window)
        chat_data = post_local_body(url, chat_body, timeout=timeout, budget_body=budget_body)
    served_model = str(chat_data.get('model') or '').strip() or None
    model_mismatch = bool(served_model and model and served_model != model)
    meta = dict(provider='local', context_window=ctx_window, preflight_prompt_tokens=prompt_tokens,
                preflight_tokens_measured=measured,
                requested_model=model,
                served_model=served_model,
                resolved_model=served_model or model,
                model_mismatch=model_mismatch)
    return chat_body, chat_data, meta


def _chat_message(message: dict) -> dict:
    content = message['content']
    if isinstance(content, str):
        return dict(role=message['role'], content=content)
    parts = []
    for part in content:
        kind = part.get('type')
        if kind in ('input_text', 'output_text', 'text'):
            parts.append(dict(type='text', text=part['text']))
        elif kind == 'input_image':
            image = dict(url=part['image_url'])
            if 'detail' in part:
                image['detail'] = part['detail']
            parts.append(dict(type='image_url', image_url=image))
        elif kind == 'input_file':
            parts.append(dict(type='file', file={k: part[k] for k in ('file_id', 'filename', 'file_data') if k in part}))
        else:
            raise NotSentError(f'Unsupported chat input block {kind!r}')
    if all(part['type'] == 'text' for part in parts):
        content = ''.join(part['text'] for part in parts)
    else:
        content = parts
    return dict(role=message['role'], content=content)


def chat_payload(body: dict) -> dict:
    """Adapt the text, message and structured-output fields shared by the two APIs."""
    messages = []
    if body.get('instructions'):
        messages.append(dict(role='system', content=body['instructions']))
    value = body.get('input')
    if isinstance(value, str):
        messages.append(dict(role='user', content=value))
    elif isinstance(value, list):
        messages.extend(_chat_message(message) for message in value)
    else:
        raise NotSentError('The inference request requires text or message input')
    request = dict(model=body['model'], messages=messages)
    if 'max_output_tokens' in body:
        request['max_tokens'] = body['max_output_tokens']
    fmt = ((body.get('text') or {}).get('format') or {})
    if fmt.get('type') == 'json_schema':
        request['response_format'] = dict(type='json_schema', json_schema={k: v for k, v in fmt.items() if k != 'type'})
    elif fmt.get('type') == 'json_object':
        request['response_format'] = dict(type='json_object')
    if effort := (body.get('reasoning') or {}).get('effort'):
        request['reasoning_effort'] = effort
    if 'temperature' in body:
        request['temperature'] = body['temperature']
    if tools := body.get('tools'):
        if any(tool.get('type') != 'function' for tool in tools):
            raise NotSentError('Provider-hosted tools require a Responses endpoint')
        request['tools'] = [dict(type='function', function={k: v for k, v in tool.items() if k != 'type'})
                            for tool in tools]
    return request


def _normalize_chat(chat: dict, model: str, provider: str, **meta) -> dict:
    choice = (chat.get('choices') or [{}])[0]
    message = choice.get('message') or {}
    finish = choice.get('finish_reason') or 'stop'
    served_model = str(chat.get('model') or '').strip() or None
    model_mismatch = bool(provider == 'local' and served_model and model and served_model != model)
    wary_meta = dict(meta)
    wary_meta.update(
        provider=provider,
        finish_reason=finish,
        requested_model=model,
        served_model=served_model,
        resolved_model=served_model or model,
        model_mismatch=model_mismatch,
        chat_response=chat,
    )
    data = dict(id=chat.get('id'), model=served_model or model,
                status='completed' if finish in ('stop', 'tool_calls') else 'incomplete',
                output=[dict(type='message', role='assistant',
                             content=[dict(type='output_text', text=message.get('content') or '')])],
                _wary=wary_meta)
    if message.get('refusal'):
        data['incomplete_details'] = {'reason': 'schema_validation_failed'}
        data['message'] = message['refusal']
    if usage := chat.get('usage'):
        prompt = usage.get('prompt_tokens') or 0
        completion = usage.get('completion_tokens') or 0
        details = usage.get('prompt_tokens_details') or {}
        data['usage'] = dict(input_tokens=prompt, output_tokens=completion,
                             total_tokens=usage.get('total_tokens', prompt + completion),
                             input_tokens_details=dict(cached_tokens=details.get('cached_tokens', 0),
                                                       cache_write_tokens=details.get('cache_write_tokens', 0)))
    return data


def post_responses(body, key='', timeout=None, wait_for_flex=True, *, provider=None):
    """Dispatch a Responses-shaped call, normalizing Chat Completions replies for callers."""
    body = dict(body)
    model = body.get('model')
    route = check_route(model, provider=provider)
    if route == 'codex-seat':
        from wary.extract import codex_seat
        with _zero_cost_reservation(body):
            return codex_seat.extract(body, timeout=timeout or 900)
    if route == 'claude-seat':
        from wary.extract import claude_seat
        with _zero_cost_reservation(body):
            return claude_seat.extract(body, timeout=timeout or 900)
    if route == 'local':
        request = chat_payload(body)
        if request.get('tools'):
            raise NotSentError('The local extraction path does not support tools')
        _, reply, meta = post_local_chat(request['messages'], int(request.get('max_tokens') or 4096), model=model,
                                         response_format=request.get('response_format'),
                                         temperature=request.get('temperature', 0),
                                         reasoning_effort=request.get('reasoning_effort'),
                                         timeout=timeout, budget_body=body)
        meta.pop('provider', None)
        meta.pop('resolved_model', None)
        data = _normalize_chat(reply, model, route, tier='local', tier_requested='local', fell_back=False, **meta)
        data['service_tier'] = 'local'
        return data
    settings = owner.provider_config(route)
    timeout = timeout if timeout is not None else float(owner.env('API_TIMEOUT') or settings.get('timeout') or 900)
    if route == 'antigravity':
        with _zero_cost_reservation(body):
            return _agy().post_responses(body, timeout=timeout)
    url = provider_api_url(route)
    protocol = settings.get('protocol') or ('responses' if _official(url) else 'chat_completions')
    if protocol not in ('responses', 'chat_completions'):
        raise NotSentError(f'Unknown inference protocol {protocol!r}')
    official = _official(url) and protocol == 'responses'
    allow_standard = standard_tier_allowed(route)
    requested_tier = None
    if official:
        requested_tier = str(body.get('service_tier') or tier_wanted(route)).strip().lower()
        if requested_tier != 'flex' and not (allow_standard and requested_tier in ('standard', 'auto', 'default')):
            raise SystemExit(f"service_tier={requested_tier} refused: full-priced calls require WARY_ALLOW_STANDARD_TIER=1")
        if requested_tier == 'flex' and str(model or '').strip().lower().startswith(_NON_FLEX_MODEL_PREFIXES):
            raise NotSentError(
                f"Model {model!r} does not support OpenAI Flex tier. Set WARY_ALLOW_STANDARD_TIER=1 "
                "(or `service_tier: standard` under `llm.providers.openai` in config/wary.yaml) or select a Flex-capable model."
            )
        if requested_tier == 'standard':
            body.pop('service_tier', None)
        else:
            body['service_tier'] = requested_tier
    else:
        for field in ('service_tier', 'prompt_cache_options'):
            body.pop(field, None)
    wire = chat_payload(body) if protocol == 'chat_completions' else body
    endpoint = f'{url}/{"chat/completions" if protocol == "chat_completions" else "responses"}'
    try:
        _rates_for(model, route)
        credential = inference_credential(key, route, url, settings)
    except ValueError as exc:
        raise NotSentError(str(exc)) from None
    limit = float(owner.env('FLEX_WAIT_HOURS') or FLEX_WAIT_HOURS) * 3600
    waits, waited, pause, first_error = 0, 0.0, FLEX_WAIT_FIRST, None
    while True:
        req = urllib.request.Request(endpoint, data=json.dumps(wire, ensure_ascii=official).encode('utf-8'),
                                     headers={'Content-Type': 'application/json'})
        req.add_unredirected_header('Authorization', 'Bearer ' + credential)
        reservation = None
        if owner.env('CONCURRENT_BUDGET') == '1':
            # Reserve conservatively for the entire serialized text request,
            # including instructions/schema, at one token per UTF-8 byte.
            # Actual measured usage releases the unused headroom on settlement.
            maximum = ceiling(len(req.data), body['max_output_tokens'], chars_per_token=1.0, model=model, provider=route)
            try:
                reservation = concurrent_budget.reserve(maximum, body)
            except holds.NightlyGateClosed:
                raise
            except SystemExit as refused:
                raise NotSentExit(refused.code) from None
            except RuntimeError as refused:
                raise NotSentError(str(refused)) from None
        else:
            concurrent_budget._caller_gate()
        settled = False
        try:
            try:
                with urllib.request.urlopen(req, timeout=timeout) as r:
                    data = json.load(r)
            except urllib.error.HTTPError as e:
                raw = e.read().decode(errors='replace')
                flex_refusal = official and e.code == 429 and 'flex_unavailable' in raw
                concurrent_budget.settle(reservation, 0.0 if e.code < 500 else None,
                                         status='uncharged' if e.code < 500 else 'uncertain',
                                         # A traced run counts every dispatch, including zero-dollar Flex rejections.
                                         counts_call=not flex_refusal or bool(owner.env('API_TRACE_RUN')))
                settled = True
                if wait_for_flex and requested_tier == 'flex' and flex_refusal and waited + pause <= limit:
                    first_error = first_error or dict(status=e.code, body=raw[:300])
                    print(f'flex unavailable; waiting {pause}s (waited {round(waited)}s so far), never resending at standard',
                          file=sys.stderr, flush=True)
                    time.sleep(pause)
                    waits, waited, pause = waits + 1, waited + pause, min(pause * 2, FLEX_WAIT_MOST)
                    continue
                raise urllib.error.HTTPError(e.url, e.code, e.msg, e.headers, io.BytesIO(raw.encode())) from None
            if protocol == 'chat_completions':
                data = _normalize_chat(data, model, route)
            concurrent_budget.settle(reservation,
                                     cost(data['usage'], data.get('service_tier'), model, provider=route)
                                     if data.get('usage') else None,
                                     status='settled' if data.get('usage') else 'uncertain')
            settled = True
            data['_wary'] = dict(data.get('_wary') or {}, tier_requested=requested_tier, fell_back=False,
                                 first_error=first_error, flex_waits=waits, flex_waited_seconds=round(waited),
                                 protocol=protocol, provider=route,
                                 requested_model=model, served_model=data.get('model') or None)
            # Flex is a prerequisite unless WARY_ALLOW_STANDARD_TIER=1: a response served at another tier stops
            # the caller so full-priced fallback never happens silently.
            if official and not allow_standard and data.get('service_tier') != 'flex':
                stop = SystemExit(f"served at service_tier={data.get('service_tier')!r}, not flex: stopped "
                                  f"(response id {data.get('id')}, ${cost(data.get('usage') or {}, None, model, provider=route):.4f})")
                stop.response = data  # the paid body, so the caller saves it before stopping
                raise stop
            return data
        except BaseException as e:
            # An interrupted or unusable response may still have been billed. Keep the ceiling and the call.
            if not settled:
                try:
                    concurrent_budget.settle(reservation, None, status='uncertain',
                                             note=f'{type(e).__name__}: {str(e)[:200]}')
                except Exception:
                    pass
            raise
