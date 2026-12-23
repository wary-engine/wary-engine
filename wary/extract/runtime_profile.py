"""Select API or explicit local components at the application's entrypoints.

No service, graph, indexes or model requests are constructed by import/configure.
Local graph construction requires an explicit, verified compatible database.
"""
from __future__ import annotations

import hashlib
import ipaddress
import json
import math
import os
from pathlib import Path
import sys
from datetime import datetime, timezone
from urllib.parse import urlsplit

if not __package__:
    import sys as _sys
    from pathlib import Path as _Path
    _pkg_parent = str(_Path(__file__).resolve().parents[2])
    if _pkg_parent not in _sys.path:
        _sys.path.insert(0, _pkg_parent)
from wary.intake import owner
from wary.extract import api_billing
ROOT = owner.ROOT
EMBEDDING_ID = 'nomic-embed-text-v1.5:f7af6f66802f4df86eda10fe9bbcfc75c39562bed48ef6ace719a251cf1c2fdb:768'
OPENAI_URL = api_billing.OPENAI_URL
LOCAL_EMBEDDING_DEFAULTS = dict(model='nomic-local', dimensions=768, window=2048, reranker_window=512)


class EmbeddingRegistryMissingError(ValueError):
    """The selected database is empty and has no embedding registry from a writer."""


def inference_credential(url, provider, *, key=''):
    """Only the official origin can receive an OpenAI key. Compatible endpoints name their own key."""
    parsed = urlsplit(url)
    if parsed.username or parsed.password or parsed.query or parsed.fragment or not parsed.hostname:
        raise ValueError('Inference URL must be an origin and API path without credentials, query or fragment')
    loopback = parsed.hostname == 'localhost' or _is_loopback_ip(parsed.hostname)
    if loopback:
        if parsed.scheme not in ('http', 'https'):
            raise ValueError('Loopback inference requires HTTP or HTTPS')
    elif parsed.scheme != 'https':
        raise ValueError('Remote inference requires HTTPS')
    settings = provider
    expected_url = provider.get('api_url')
    if not expected_url or api_billing._origin(expected_url) != api_billing._origin(url):
        if expected_url and not loopback and not key:
            raise ValueError('Compatible inference URL must match its configured credential origin')
        if loopback or expected_url:
            settings = {}
    key_env = settings.get('api_key_env')
    official = api_billing._official(url)
    if not loopback and not official and not key:
        if key_env == 'OPENAI_API_KEY' or not (key_env or settings.get('api_key')):
            raise ValueError('Compatible inference requires an endpoint-specific api_key_env or api_key')
    configured_key = (owner.secret(key_env) if key_env else None) or settings.get('api_key')
    official_key = owner.secret('OPENAI_API_KEY') if official else None
    if not key and loopback:
        key = configured_key or owner.local_llm_api_key()
    if not (key or configured_key or official and official_key):
        return ''
    return api_billing.inference_credential(key=key, url=url, settings=settings, use_env=False)


def _is_loopback_ip(host):
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def local_embedding_backend() -> str:
    """Return 'http' (loopback server default) or 'onnx' (in-process CPU fallback when no suitable GPU exists)."""
    raw = (owner.env('LOCAL_EMBEDDING_BACKEND') or owner.local_embedding_config().get('backend') or 'http').strip().lower()
    if raw not in ('http', 'onnx'):
        raise ValueError(f"embedder.local.backend must be 'http' or 'onnx', got {raw!r}")
    return raw


def local_embedding_settings():
    configured = owner.local_embedding_config()
    return {name: type(default)(configured.get(name, default))
            for name, default in LOCAL_EMBEDDING_DEFAULTS.items()}


def local_embedding_id():
    settings = local_embedding_settings()
    backend = local_embedding_backend()
    if backend == 'onnx':
        return 'onnx:' + json.dumps([
            settings['model'], int(settings['dimensions']), int(settings['window']),
        ], separators=(',', ':'))
    endpoint = owner.local_embedding_url()
    if endpoint == owner.DEFAULT_LOCAL_EMBEDDING_URL and all(
            settings[name] == LOCAL_EMBEDDING_DEFAULTS[name] for name in ('model', 'dimensions', 'window')):
        return EMBEDDING_ID
    # A config change must never silently reuse a graph built in another vector space.
    return 'local:' + json.dumps([
        endpoint, settings['model'], int(settings['dimensions']), int(settings['window']),
    ], separators=(',', ':'))


def profile_embedding_provider(profile, config, *, override=None, llm_provider=None):
    """An explicit API profile can select the stock cloud preset from the stock local template."""
    override = override or owner.env('EMBEDDER_PROVIDER')
    selected = override or (config.get('embedder') or {}).get('provider')
    if profile == 'local':
        if override and override != 'local':
            raise ValueError('The local graph profile requires the local embedder')
        return 'local'
    if selected == 'local':
        configured_llm = (config.get('llm') or {}).get('provider')
        llm_provider = llm_provider or owner.env('LLM_PROVIDER') or owner.env('PROVIDER')
        if override or configured_llm != 'local' or llm_provider not in (None, 'openai'):
            raise ValueError('The API graph profile cannot use local Nomic embeddings. Use --profile local '
                             'and an explicit extraction --provider, or select an API embedder in config.')
        return 'openai'
    return selected or 'openai'


def configure(name=None):
    name = name or owner.default_profile()
    if name not in ('api', 'local'):
        raise ValueError('WARY_PROFILE must be api or local')
    os.environ['WARY_PROFILE'] = name
    os.environ.setdefault('GRAPHITI_TELEMETRY_ENABLED', 'false')
    if name == 'local':
        # These must precede Graphiti imports: dimension constants are import-time.
        os.environ['GRAPHITI_TELEMETRY_ENABLED'] = 'false'
        os.environ['HF_HUB_OFFLINE'] = '1'
        os.environ['TRANSFORMERS_OFFLINE'] = '1'
        os.environ['EMBEDDING_DIM'] = str(int(local_embedding_settings()['dimensions']))
        packages = owner.env('LOCAL_PYTHON_EXTRA')
        if packages and os.path.isdir(packages) and packages not in sys.path:
            sys.path.append(packages)
    else:
        config = owner.load_config()
        emb = config.get('embedder') or {}
        provider = profile_embedding_provider(name, config)
        named = (emb.get('providers') or {}).get(provider) or {}
        os.environ['EMBEDDING_DIM'] = str(int(named.get('dimensions') or emb.get('dimensions') or 1536))
    return name


def local():
    return owner.default_profile() == 'local'


def target():
    owner.load_env_defaults()
    uri = owner.env('LOCAL_NEO4J_URI')
    database = owner.env('LOCAL_NEO4J_DATABASE')
    if not uri and not database:
        env_uri = (os.environ.get('NEO4J_URI') or '').strip()
        env_db = (os.environ.get('NEO4J_DATABASE') or '').strip()
        if env_uri and env_db:
            uri, database = env_uri, env_db
    elif not uri or not database:
        raise ValueError('Local profile requires explicit WARY_LOCAL_NEO4J_URI and WARY_LOCAL_NEO4J_DATABASE')
    if not uri or not database:
        raise ValueError('Local profile requires explicit WARY_LOCAL_NEO4J_URI and WARY_LOCAL_NEO4J_DATABASE (or loopback NEO4J_URI and NEO4J_DATABASE)')
    return canonical_target(uri, database)


def canonical_target(uri, database):
    """Normalize the actual local connection URI as well as registry identity.

    localhost deliberately connects to IPv4. IPv6 remains a distinct endpoint:
    separate servers can bind ::1 and 127.0.0.1 at the same port.
    """
    parsed = urlsplit(uri)
    if (parsed.scheme not in ('bolt', 'neo4j') or parsed.username or parsed.password
            or parsed.path not in ('', '/') or parsed.query or parsed.fragment
            or not isinstance(database, str) or not database.strip()):
        raise ValueError('An explicit plain loopback Neo4j target is required')
    host = parsed.hostname or ''
    if host == 'localhost':
        host = '127.0.0.1'
    try:
        address = ipaddress.ip_address(host)
        address = getattr(address, 'ipv4_mapped', None) or address
    except ValueError:
        raise ValueError('Neo4j must use loopback') from None
    if not address.is_loopback:
        raise ValueError('Neo4j must use loopback')
    host = str(address)
    if ':' in host:
        host = '[' + host + ']'
    return f'bolt://{host}:{parsed.port or 7687}', database.strip().lower()


def record_directory(uri=None, database=None):
    uri, database = canonical_target(*(target() if uri is None and database is None else (uri, database)))
    identity = hashlib.sha256((uri + '\n' + database).encode()).hexdigest()[:16]
    return ROOT / 'data/state/local-ingestion' / identity


def _local_registries():
    """Read only owned registry metadata. Audit-only older directories stay intact.

    Data-bearing checkpoints without a registry have no safe inferred target.
    Fail closed rather than silently create another checkpoint namespace.
    """
    root = ROOT / 'data/state/local-ingestion'
    if not root.exists():
        return []
    found = []
    for directory in sorted(path for path in root.iterdir() if path.is_dir()):
        path = directory / 'embedding-profile.json'
        if not path.exists():
            if any((directory / name).exists() and (directory / name).stat().st_size
                   for name in ('loaded.jsonl', 'invalidations.jsonl')):
                raise ValueError('Local ingestion records lack an embedding registry; review before reuse')
            continue  # An inference audit alone is not an initialized local graph.
        try:
            value = json.loads(path.read_text(encoding='utf-8'))
            if set(value) != {'uri', 'database', 'embedding'} or not isinstance(value['embedding'], str):
                raise ValueError
            identity = canonical_target(value['uri'], value['database'])
        except (ValueError, TypeError, KeyError):
            raise ValueError('Local embedding registry is invalid; review before reuse') from None
        found.append((path, identity, value))
    return found


def _registered_target(uri, database):
    identity = canonical_target(uri, database)
    path = record_directory(*identity) / 'embedding-profile.json'
    matches = [(p, value) for p, key, value in _local_registries() if key == identity]
    if not matches:
        return None
    if len(matches) != 1 or matches[0][0] != path:
        raise ValueError('Legacy or duplicate target registry requires explicit archive/reconciliation')
    value = matches[0][1]
    if value['embedding'] != local_embedding_id():
        raise ValueError('Local embedding profile does not match the selected database')
    return value


def assert_api_target_compatible(service):
    """Filesystem-only guard, called BEFORE vendor API-client initialization.

    The pinned vendor API initializer defaults to database neo4j even when its
    config names another database, so check both actual and configured names.
    """
    config = service.config.database
    if config.provider.lower() != 'neo4j':
        return
    provider = config.providers.neo4j
    uri = os.environ.get('NEO4J_URI', getattr(provider, 'uri', 'bolt://localhost:7687'))
    database = getattr(provider, 'database', 'neo4j')
    if isinstance(service, GraphitiService):
        selected = database_driver_config(config)
        uri, database = selected['uri'], selected['database']
    # This guard does not impose the local profile's endpoint restriction on the
    # existing API configuration. Remote Neo4j targets cannot match a loopback
    # registry; supported TLS spellings of a loopback endpoint still can.
    parsed = urlsplit(uri)
    if parsed.scheme not in ('bolt', 'neo4j', 'bolt+s', 'bolt+ssc', 'neo4j+s', 'neo4j+ssc'):
        raise ValueError('Cannot identify the configured Neo4j target')
    normalized = parsed._replace(scheme='bolt').geturl()
    try:
        # Our driver receives database= explicitly. Older vendor services may
        # connect to their default even when configured with another database.
        names = (database,) if isinstance(service, GraphitiService) else (database, 'neo4j')
        identities = {canonical_target(normalized, name) for name in names}
        if parsed.hostname == 'localhost':
            # Vendor API initialization still receives literal localhost and
            # may resolve IPv6. Refuse either registered binding without DNS.
            ipv6 = f'bolt://[::1]:{parsed.port or 7687}'
            identities.update(canonical_target(ipv6, name) for name in names)
    except ValueError:
        # A non-loopback target is outside the local registry's identity domain.
        host = parsed.hostname or ''
        try:
            address = ipaddress.ip_address(host)
        except ValueError:
            if host and host != 'localhost':
                return
        else:
            if not address.is_loopback:
                return
        raise
    if any(identity in identities and not value['embedding'].startswith('api:')
           for _, identity, value in _local_registries()):
        raise ValueError('API profile cannot use a database registered for local embeddings')


def group():
    return owner.default_group()


async def check_api_embeddings(config, *, read_only):
    """Inspect the target before any index creation, request or first embedding-space claim."""
    from neo4j import AsyncGraphDatabase
    db = database_driver_config(config.database)
    uri, database = canonical_target(db['uri'], db['database'])
    expected = dict(uri=uri, database=database, embedding='api:' + json.dumps([
        selected_endpoint(config.embedder).api_url.rstrip('/'), config.embedder.model,
        config.embedder.dimensions], separators=(',', ':')))
    path = record_directory(uri, database) / 'embedding-profile.json'
    matches = [(p, value) for p, key, value in _local_registries() if key == (uri, database)]
    if matches and matches != [(path, expected)]:
        raise ValueError('Embedding registry disagrees with the selected API endpoint/model/dimension or target')
    async with AsyncGraphDatabase.driver(uri, auth=(db['user'], db['password'])) as checker:
        async def read(query):
            rows, _, _ = await checker.execute_query(query, database_=database, routing_='r')
            return rows
        if not matches and (await read('MATCH (n) RETURN count(n) AS count'))[0]['count']:
            raise ValueError('API startup requires an empty database or an existing matching embedding registry')
        for row in await read('SHOW INDEXES YIELD type, state, options RETURN type, state, options'):
            if row['state'] != 'ONLINE':
                raise ValueError('Selected database has an index that is not ONLINE')
            if row['type'] == 'VECTOR' and row['options'].get('indexConfig', {}).get('vector.dimensions') != config.embedder.dimensions:
                raise ValueError('Selected database has incompatible or unspecified vector dimensions')
        if read_only and not matches:
            raise EmbeddingRegistryMissingError('Read-only API startup requires an embedding registry from a verified writer')
        for prop in ('(n)', '()-[n]->()'):
            field = 'n.name_embedding' if prop == '(n)' else 'n.fact_embedding'
            rows = await read(f'MATCH {prop} WHERE {field} IS NOT NULL RETURN DISTINCT size({field}) AS dimension')
            if any(row['dimension'] != config.embedder.dimensions for row in rows):
                raise ValueError('Stored embeddings have incompatible dimensions')
    return path, expected


def validate_api_config(config):
    if trace_run := owner.env('API_TRACE_RUN'):
        from wary.extract import api_transport
        if owner.env('CONCURRENT_BUDGET') != '1' or not Path(owner.env('LEDGER') or '').is_absolute():
            raise ValueError('API tracing requires the shared absolute ledger and concurrent budget')
        api_transport.trace_directory(trace_run)
    if not selected_endpoint(config.llm).api_key or not selected_endpoint(config.embedder).api_key:
        raise ValueError('Missing inference credential for the selected LLM or embedding endpoint')
    if not 0 <= config.llm.rerank_max_passages <= 20:
        raise ValueError('rerank_max_passages must be 0–20 (per search)')
    if config.embedder.dimensions < 1:
        raise ValueError('The embedding dimension must be positive')
    if owner.env('CONCURRENT_BUDGET') == '1' and (
            not math.isfinite(config.embedder.input_rate) or config.embedder.input_rate <= 0):
        raise ValueError('A budgeted API writer requires a positive embedder input_rate per million tokens')


def record_request(row):
    path = record_directory() / 'inference-requests.jsonl'
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open('a', encoding='utf-8') as stream:
        stream.write(json.dumps(dict(at=datetime.now(timezone.utc).isoformat(), **row)) + '\n')


SCRUB_OVERHEAD = 3000       # tokens
SCRUB_CHARS_PER_TOKEN = 3.0


def scrub_source(scrub_module, raw, screen_list, *, context, cleaner, send_cloud=False, screen_metadata=(),
                 review_context=None):
    """Check the same capture and give flagged local work its own call budget."""
    review = {'review_context': review_context} if review_context is not None else {}
    if not local():
        return scrub_module.scrub(raw, screen_list, context=context, cleaner=cleaner, send_cloud=send_cloud,
                                  screen_metadata=screen_metadata, **review)
    try:
        cleaned = cleaner(raw)
        if not isinstance(cleaned, str) or not cleaned.strip():
            raise ValueError('empty or invalid cleaned session')
    except Exception as exc:
        matches = scrub_module.screen_capture(raw, screen_list, context=context, metadata=screen_metadata, **review)
        return scrub_module.ScrubResult('retry_required', None, matches,
                                       reason=f'cleanup failed ({type(exc).__name__})')
    matches = scrub_module.screen_capture(raw, screen_list, context=context,
                                         metadata=screen_metadata, cleaned=cleaned, **review)
    if not matches.flagged:
        return scrub_module.ScrubResult('clean', cleaned, matches)
    import httpx
    from openai import OpenAI
    from wary.extract import gpu
    from wary.extract.local_profile import LocalProfile, RequestAudit, LocalScrubResponses
    profile = LocalProfile()
    from dataclasses import replace
    model = owner.role_model('scrub', 'SCRUB_MODEL', profile.model, provider='local')
    profile = replace(profile, model=model, llm_url=owner.local_llm_api_base(model),
                      api_key=owner.local_llm_api_key(model), context_window=owner.local_context_size(model=model))
    audit = RequestAudit([profile.llm_url], record_request, context_window=profile.context_window,
                         api_key=profile.api_key)
    # Windows for a session too long for one local call: the context
    # less the reply budget and SCRUB_OVERHEAD tokens for instructions, metadata and a repair draft, at
    # SCRUB_CHARS_PER_TOKEN. Measured ~4.1 characters per local-model token on a reference session (115,862 characters,
    # 29,550 tokens); 3.0 keeps a margin for denser text.
    max_chars = int((profile.context_window - profile.max_tokens - SCRUB_OVERHEAD) * SCRUB_CHARS_PER_TOKEN)
    with gpu.inference_owner(profile.llm_url, 'wary.intake.scrub'), OpenAI(
        api_key=profile.api_key, base_url=profile.llm_url, max_retries=0,
        http_client=httpx.Client(trust_env=False, follow_redirects=False, timeout=240,
                                 event_hooks={'request': [audit.guard]}),
    ) as client:
        return scrub_module.scrub(raw, screen_list, context=context, cleaner=lambda _: cleaned,
                                  client=LocalScrubResponses(client, profile), max_chars=max_chars,
                                  screen_metadata=screen_metadata, **review)


def embedding_init_lock(uri, database, read_only):
    """Serialize the two writer profiles' first empty check, index setup and registration."""
    from contextlib import nullcontext
    from wary.intake.process_lock import locked
    if read_only:
        return nullcontext()
    registry_dir = record_directory(uri, database)
    return locked(registry_dir.with_suffix('.init.lock'), timeout=0)


async def _ensure_wary_indexes(driver, *, embedding_dim: int | None = None) -> None:
    """Ensure Wary-specific Neo4j range indexes (and optional vector index) exist alongside Graphiti's indexes."""
    exec_query = getattr(driver, 'execute_query', None)
    if not callable(exec_query):
        return
    from wary.graph.backup import WARY_RANGE_INDEXES, claim_fact_embedding_vector_index, entity_name_embedding_vector_index

    statements = list(WARY_RANGE_INDEXES)
    if isinstance(embedding_dim, int) and embedding_dim > 0:
        statements.append(claim_fact_embedding_vector_index(embedding_dim))
        statements.append(entity_name_embedding_vector_index(embedding_dim))
    for cypher in statements:
        await exec_query(cypher)


async def _await_writer_indexes(client):
    # Graphiti's Neo4j driver starts this build from its constructor in an active event loop.
    # Await it before writing the registry. A second concurrent build races on fresh databases.
    build = getattr(client.driver, '_init_task', None)
    if build is None:
        await client.build_indices_and_constraints()
    else:
        await build
    emb_cfg = getattr(getattr(client, 'embedder', None), 'config', None)
    emb_dim = getattr(emb_cfg, 'embedding_dim', None)
    await _ensure_wary_indexes(client.driver, embedding_dim=emb_dim if isinstance(emb_dim, int) and emb_dim > 0 else None)


async def initialize_local(service, *, read_only=False, allow_empty_rebuild=False, require_reranker=True):
    with embedding_init_lock(*target(), read_only):
        await _initialize_local(service, read_only=read_only, allow_empty_rebuild=allow_empty_rebuild,
                                require_reranker=require_reranker)


def _validate_local_database_target(uri: str, database: str, *, existing_uri: str,
                                    existing_database: str, registered: bool = False,
                                    allow_empty_rebuild: bool = False, verified_empty: bool = False) -> None:
    if (canonical_target(uri, database) == canonical_target(existing_uri, existing_database)
            and not (registered or allow_empty_rebuild and verified_empty)):
        raise ValueError("Local embeddings require a separate database/index; a new group is insufficient")


async def _verify_local_database(checker, uri, database, existing, existing_databases, embedding_dim: int, registry, *,
                                 read_only=False, opt_in=False):
    rows, _, _ = await checker.execute_query('SHOW INDEXES YIELD type, state, options RETURN type, state, options', database_=database, routing_='r')
    for row in rows:
        if row['state'] != 'ONLINE':
            raise ValueError('Selected database has an index that is not ONLINE')
        if row['type'] == 'VECTOR':
            dim = row['options'].get('indexConfig', {}).get('vector.dimensions')
            if dim != embedding_dim:
                raise ValueError('Selected database has incompatible or unspecified vector dimensions')
    counts, _, _ = await checker.execute_query('MATCH (n) RETURN count(n) AS count', database_=database, routing_='r')
    relationships, _, _ = await checker.execute_query('MATCH ()-[r]->() RETURN count(r) AS count', database_=database, routing_='r')
    empty = counts[0]['count'] == 0 and relationships[0]['count'] == 0
    if registry is None and not empty:
        raise ValueError('Local database must be empty for first writer initialization; existing data needs an embedding identity record')
    if registry is None and read_only:
        raise EmbeddingRegistryMissingError('Read-only local startup requires an established embedding registry')
    for existing_name in existing_databases:
        _validate_local_database_target(uri, database, existing_uri=existing['uri'],
            existing_database=existing_name, registered=registry is not None,
            allow_empty_rebuild=opt_in and not read_only, verified_empty=empty)
    for query in ('MATCH (n) WHERE n.name_embedding IS NOT NULL RETURN DISTINCT size(n.name_embedding) AS dimension',
                  'MATCH ()-[r]->() WHERE r.fact_embedding IS NOT NULL RETURN DISTINCT size(r.fact_embedding) AS dimension'):
        vectors, _, _ = await checker.execute_query(query, database_=database, routing_='r')
        if any(row['dimension'] != embedding_dim for row in vectors):
            raise ValueError('Stored embeddings have incompatible dimensions')


class _ReadOnlyDatabaseDriver:
    """Thin database-bound read-only wrapper around neo4j.AsyncDriver (no Graphiti/LLM/embedder init)."""

    def __init__(self, driver, database: str):
        self._driver = driver
        self._database = database

    async def execute_query(self, query, **params):
        params.setdefault('database_', self._database)
        params.setdefault('routing_', 'r')
        return await self._driver.execute_query(query, **params)

    async def close(self):
        await self._driver.close()


async def open_local_readonly_driver():
    """Verify the local Neo4j target with full index/registry/dimension checks and return a read-only driver.

    Skips importing local_profile/graphiti_core and constructing unused LLM/embedder HTTP clients for pure Cypher reads.
    """
    from neo4j import AsyncGraphDatabase

    cfg = GraphitiConfig()
    if cfg.database.provider.lower() != 'neo4j':
        raise ValueError('The local profile requires the inspected Neo4j path')
    existing = database_driver_config(cfg.database)
    existing_database = getattr(cfg.database.providers.neo4j, 'database', 'neo4j')
    existing_databases = dict.fromkeys((existing_database, 'neo4j'))
    uri, database = canonical_target(*target())
    registry = _registered_target(uri, database)
    embedding_dim = int(local_embedding_settings()['dimensions'])
    if embedding_dim < 1:
        raise ValueError('Positive embedding dimension is required')
    driver = AsyncGraphDatabase.driver(uri, auth=(existing['user'], existing['password']))
    try:
        await _verify_local_database(driver, uri, database, existing, existing_databases, embedding_dim, registry,
                                     read_only=True, opt_in=False)
    except BaseException:
        await driver.close()
        raise
    return _ReadOnlyDatabaseDriver(driver, database)


async def initialize_empty_local_embedding_registry(
    *,
    config_path: Path | None = None,
    neo4j_password: str | None = None,
) -> dict:
    """Safely initialize Graphiti indexes and local embedding-profile.json on a verified-empty Neo4j database.

    Preserves the read-only guarantee of `wary serve` while letting onboarding establish the
    local embedding space before first ingest. Refuses any populated unregistered database,
    any database registered for a different embedding space, or any incompatible vector index.
    """
    from neo4j import AsyncGraphDatabase
    from graphiti_core.driver.neo4j_driver import Neo4jDriver

    if config_path is not None:
        os.environ['CONFIG_PATH'] = str(config_path)
        os.environ['WARY_CONFIG'] = str(config_path)
        owner._CONFIG_CACHE = None
    configure('local')
    cfg = GraphitiConfig(str(config_path) if config_path is not None else None)
    if cfg.database.provider.lower() != 'neo4j':
        raise ValueError('The local profile requires the inspected Neo4j path')
    existing = database_driver_config(cfg.database)
    if neo4j_password and not existing.get('password'):
        existing = {**existing, 'password': neo4j_password}
    existing_database = getattr(cfg.database.providers.neo4j, 'database', 'neo4j')
    existing_databases = dict.fromkeys((existing_database, 'neo4j'))
    uri, database = canonical_target(*target())
    embedding_id = local_embedding_id()
    embedding_dim = int(local_embedding_settings()['dimensions'])
    if embedding_dim < 1:
        raise ValueError('Positive embedding dimension is required')
    registry_path = record_directory(uri, database) / 'embedding-profile.json'

    with embedding_init_lock(uri, database, read_only=False):
        registry = _registered_target(uri, database)
        async with AsyncGraphDatabase.driver(uri, auth=(existing['user'], existing['password'])) as checker:
            await _verify_local_database(
                checker,
                uri,
                database,
                existing,
                existing_databases,
                embedding_dim,
                registry,
                read_only=False,
                opt_in=True,
            )
        if registry is not None:
            return {
                'status': 'already_initialized',
                'uri': uri,
                'database': database,
                'embedding': embedding_id,
                'dimensions': embedding_dim,
                'registry_path': str(registry_path),
            }
        driver = Neo4jDriver(uri, existing['user'], existing['password'], database=database)
        try:
            init_task = getattr(driver, '_init_task', None)
            if init_task is not None:
                await init_task
            else:
                await driver.build_indices_and_constraints()
            await _ensure_wary_indexes(driver, embedding_dim=embedding_dim)
        finally:
            await driver.close()
        # Wait briefly for newly created Neo4j indexes to reach ONLINE before recording the registry.
        import asyncio
        import time as _time
        deadline = _time.monotonic() + 15.0
        async with AsyncGraphDatabase.driver(uri, auth=(existing['user'], existing['password'])) as wait_checker:
            while True:
                rows, _, _ = await wait_checker.execute_query(
                    'SHOW INDEXES YIELD state RETURN state',
                    database_=database,
                    routing_='r',
                )
                if all(r['state'] == 'ONLINE' for r in rows):
                    break
                if _time.monotonic() >= deadline:
                    raise ValueError('Newly created Neo4j indexes did not reach ONLINE state in time')
                await asyncio.sleep(0.25)
        registry_path.parent.mkdir(parents=True, exist_ok=True)
        payload_text = json.dumps(dict(uri=uri, database=database, embedding=embedding_id))
        tmp_path = registry_path.with_name(f'.{registry_path.name}.{os.getpid()}.tmp')
        try:
            tmp_path.write_text(payload_text, encoding='utf-8')
            if registry_path.exists():
                raise FileExistsError(f'Embedding registry already exists: {registry_path}')
            tmp_path.replace(registry_path)
        except BaseException:
            tmp_path.unlink(missing_ok=True)
            raise
        return {
            'status': 'initialized',
            'uri': uri,
            'database': database,
            'embedding': embedding_id,
            'dimensions': embedding_dim,
            'registry_path': str(registry_path),
        }


def validate_local_target_preflight(
    config,
    *,
    read_only: bool = False,
    allow_empty_rebuild: bool = False,
    target_validator=None,
):
    """Pure pre-network validation of the local Neo4j target and embedding registry.

    Mirrors the early local-target checks in _initialize_local without opening
    any Neo4j connection, so batch ingest fails fast before extraction on
    unregistered target collisions or mismatched embedding registries while
    offline/outage workflows can still preserve pending records.
    """
    if config.database.provider.lower() != 'neo4j':
        raise ValueError('The local profile requires the inspected Neo4j path')
    existing = database_driver_config(config.database)
    existing_database = getattr(
        getattr(getattr(config.database, 'providers', None), 'neo4j', None),
        'database',
        None,
    ) or existing['database']
    # The pinned API initializer drops the configured database and defaults to
    # neo4j. Protect both names, consistently with assert_api_target_compatible.
    existing_databases = dict.fromkeys((existing_database, existing['database'], 'neo4j'))
    uri, database = canonical_target(*target())
    # Validate active local embedding backend/settings even before a registry exists.
    local_embedding_id()
    embedding_dim = int(local_embedding_settings()['dimensions'])
    if embedding_dim < 1:
        raise ValueError('Positive embedding dimension is required')
    registry = _registered_target(uri, database)
    opt_in = allow_empty_rebuild or owner.env('LOCAL_ALLOW_EMPTY_REBUILD') == '1'
    # Match _verify_local_database's unconditional existing-target normalization even
    # when opt_in or a matching registry is present, so non-loopback/TLS NEO4J_URI
    # mismatches fail before extraction rather than after.
    for existing_name in existing_databases:
        canonical_target(existing['uri'], existing_name)
    # Preserve the old early rejection with no database/client construction when
    # no deliberate rebuild was selected and no matching registry exists.
    if not read_only and not opt_in and registry is None:
        validator = target_validator or _validate_local_database_target
        for existing_name in existing_databases:
            validator(uri, database, existing_uri=existing['uri'],
                      existing_database=existing_name, registered=registry is not None)
    return uri, database, registry, existing, existing_databases, opt_in


async def _initialize_local(service, *, read_only=False, allow_empty_rebuild=False, require_reranker=True):
    """Bypass vendor initialize, which can silently construct remote defaults.

    Read-only index/embedding checks happen before Neo4jDriver construction, whose
    normal constructor schedules index work. No database/reset is created here.
    First use of the API target additionally requires allow_empty_rebuild=True
    or WARY_LOCAL_ALLOW_EMPTY_REBUILD=1,
    an entirely empty graph and compatible ONLINE indexes. A matching registry permits later reopen, with
    stored vector lengths checked again. Read-only startup never creates one.
    """
    from neo4j import AsyncGraphDatabase
    from wary.extract import local_profile
    from wary.extract import memory_model
    from graphiti_core.driver.neo4j_driver import Neo4jDriver
    from graphiti_core import Graphiti

    uri, database, registry, existing, existing_databases, opt_in = validate_local_target_preflight(
        service.config,
        read_only=read_only,
        allow_empty_rebuild=allow_empty_rebuild,
        target_validator=local_profile.validate_database_target,
    )
    registry_path = record_directory(uri, database) / 'embedding-profile.json'
    profile = local_profile.LocalProfile()
    async with AsyncGraphDatabase.driver(uri, auth=(existing['user'], existing['password'])) as checker:
        await _verify_local_database(checker, uri, database, existing, existing_databases, profile.embedding_dim, registry,
                                     read_only=read_only, opt_in=opt_in)

    components = local_profile.build_components(profile, record=record_request, require_reranker=require_reranker)

    driver = None
    try:
        local_profile.install_query_boundaries()
        driver_type = _read_only_neo4j_driver(Neo4jDriver) if read_only else Neo4jDriver
        driver = driver_type(uri, existing['user'], existing['password'], database=database)
        service.client = Graphiti(graph_driver=driver, llm_client=components.llm,
                                 embedder=components.embedder, cross_encoder=components.reranker,
                                 max_coroutines=1)
        service.resolved_neo4j_target = dict(uri=uri, database=database)
        if not read_only:
            await _await_writer_indexes(service.client)
            if registry is None:
                registry_path.parent.mkdir(parents=True, exist_ok=True)
                with registry_path.open('x', encoding='utf-8') as stream:
                    json.dump(dict(uri=uri, database=database, embedding=local_embedding_id()), stream)
        service.local_components = components
        memory_model.apply(service)
        original_close = service.client.close
        async def close():
            try:
                await original_close()
            finally:
                await components.close()
        service.client.close = close
    except BaseException:
        try:
            if driver is not None:
                await driver.close()
        finally:
            await components.close()
        raise


SEMAPHORE_LIMIT = int(os.environ.get('SEMAPHORE_LIMIT', '10'))


def _read_only_neo4j_driver(base_cls):
    """Subclass Neo4jDriver so read-only callers suppress __init__/explicit DDL tasks."""
    class ReadOnlyNeo4jDriver(base_cls):
        async def build_indices_and_constraints(self, *args, **kwargs):
            return None
    return ReadOnlyNeo4jDriver


def _expand_env(value):
    return owner._expand_vars(value)


def database_driver_config(config) -> dict:
    """Build Neo4j driver configuration from a database config object and NEO4J_* environment overrides."""
    owner.load_env_defaults()
    provider = getattr(config, 'provider', 'neo4j').lower()
    if provider != 'neo4j':
        raise ValueError(f'Unsupported Database provider: {provider}')
    neo4j_cfg = getattr(getattr(config, 'providers', None), 'neo4j', None)
    defaults = owner.neo4j_settings()
    return {
        'uri': os.environ.get('NEO4J_URI') or getattr(neo4j_cfg, 'uri', None) or defaults['uri'],
        'user': os.environ.get('NEO4J_USER') or getattr(neo4j_cfg, 'username', None) or defaults['user'],
        'password': os.environ.get('NEO4J_PASSWORD') or getattr(neo4j_cfg, 'password', None) or defaults['password'],
        'database': os.environ.get('NEO4J_DATABASE') or getattr(neo4j_cfg, 'database', None) or defaults['database'],
    }


def selected_endpoint(config):
    provider = getattr(config, 'provider', 'openai')
    endpoint = getattr(config.providers, provider, None)
    if endpoint is None:
        raise ValueError(f'Inference provider {provider!r} is not configured')
    return endpoint


def _api_endpoint(section, provider, *, llm, key='', local_graph=False):
    from types import SimpleNamespace

    named = (section.get('providers') or {}).get(provider)
    override = (owner.env('API_URL') or os.environ.get('OPENAI_API_URL')) if llm else owner.env('EMBEDDER_API_URL')
    if named is None and provider not in ('openai', 'local') and not override:
        raise ValueError(f'Inference provider {provider!r} is not configured')
    named = named or {}
    if local_graph and llm and provider != 'local' and owner.provider_is_local(provider, {'llm': section}):
        local_override = override if owner._normalize_loopback_base(override) else None
        url = owner.local_llm_api_base(provider=provider, endpoint=owner.env('LOCAL_LLM_URL') or local_override
                                       or named.get('api_url') or section.get('api_url'))
    elif provider == 'local':
        url = owner.local_llm_api_base() if llm else owner.local_embedding_url()
    else:
        default = OPENAI_URL if provider == 'openai' else None
        url = override or named.get('api_url') or section.get('api_url') or default
    if not url:
        raise ValueError(f'Inference provider {provider!r} requires an api_url')
    url = api_billing.normalize_api_url(url)
    # A configured literal key stays with its endpoint. Env overrides can name
    # the selected endpoint's credential explicitly.
    credential_settings = {k: v for k, v in section.items() if k in ('api_key', 'api_key_env')}
    if section.get('provider') and provider != section['provider']:
        credential_settings.clear()
    credential_settings.update(named)
    configured_url = named.get('api_url') or section.get('api_url')
    if configured_url and api_billing._origin(configured_url) != api_billing._origin(url):
        credential_settings.pop('api_key', None)
        credential_settings.pop('api_key_env', None)
    env_key = owner.env('API_KEY_ENV' if llm else 'EMBEDDER_API_KEY_ENV')
    if env_key:
        credential_settings['api_key_env'] = env_key
    if provider == 'local' and not llm and not key:
        key = owner.local_embedding_api_key()
    credential_settings['api_url'] = url
    timeout = float(owner.env('API_TIMEOUT') or named.get('timeout') or section.get('timeout') or 10)
    if not math.isfinite(timeout) or timeout <= 0:
        raise ValueError('API timeout must be positive and finite')
    default_protocol = 'responses' if api_billing._official(url) else 'chat_completions'
    protocol = named.get('protocol') or section.get('protocol') or default_protocol
    if llm and protocol not in ('responses', 'chat_completions'):
        raise ValueError('LLM protocol must be responses or chat_completions')
    return SimpleNamespace(api_url=url, api_key=inference_credential(url, credential_settings, key=key),
                           timeout=timeout, protocol=protocol)


class GraphitiConfig:
    """Self-contained Graphiti/MCP configuration loaded from YAML and environment variables."""

    def __init__(self, config_path: Path | str | None = None, *, profile=None, cli_args=None):
        from types import SimpleNamespace
        import yaml

        owner.load_env_defaults()
        raw_explicit = config_path or owner.env('CONFIG') or os.environ.get('CONFIG_PATH')
        chosen = Path(raw_explicit) if raw_explicit else None
        if chosen and not chosen.is_file():
            raise FileNotFoundError(f'Explicit Wary configuration does not exist: {chosen}')
        if chosen is None:
            chosen = owner.config_path()
        if chosen is None or not chosen.is_file():
            for candidate in (
                owner.ROOT / 'config/wary.yaml.example',
                owner.ROOT / 'wary.yaml.example',
            ):
                if candidate.is_file():
                    chosen = candidate
                    break
        raw = _expand_env(yaml.safe_load(chosen.read_text(encoding='utf-8')) or {}) if (chosen and chosen.is_file()) else {}
        srv = raw.get('server') or {}
        self._llm_settings = llm = raw.get('llm') or {}
        self._embedding_settings = emb = raw.get('embedder') or {}
        db = raw.get('database') or {}
        neo = ((db.get('providers') or {}).get('neo4j') or {})
        gr = raw.get('graphiti') or {}
        neo_defaults = owner.neo4j_settings()
        profile = profile or owner.default_profile(raw)
        self._local = profile == 'local'
        extraction_provider = owner.env('LLM_PROVIDER') or owner.env('PROVIDER')
        if self._local and not owner.provider_is_local(extraction_provider, raw):
            # A hosted extraction provider does not replace the local graph's LLM client.
            extraction_provider = None
        profile_provider = owner.profile_llm_provider(profile, raw)
        if self._local and not owner.provider_is_local(profile_provider, raw):
            profile_provider = 'local'
        llm_provider = (getattr(cli_args, 'llm_provider', None) or extraction_provider
                        or profile_provider or 'openai')
        emb_provider = profile_embedding_provider(profile, raw, override=getattr(cli_args, 'embedder_provider', None),
                                                 llm_provider=llm_provider)
        raw_tool_profile = str(owner.env('MCP_TOOL_PROFILE') or srv.get('tool_profile') or 'core').strip().lower()
        if raw_tool_profile not in ('core', 'full'):
            raise ValueError(f"Unsupported MCP tool_profile {raw_tool_profile!r}; expected 'core' or 'full'")
        self.server = SimpleNamespace(
            transport=srv.get('transport') or 'http',
            host=owner.env('MCP_HOST') or srv.get('host') or '127.0.0.1',
            port=int(owner.env('MCP_PORT') or srv.get('port') or 18090),
            tool_profile=raw_tool_profile,
        )
        self.llm = SimpleNamespace(
            provider=llm_provider, providers=SimpleNamespace(),
        )
        self.embedder = SimpleNamespace(
            provider=emb_provider, providers=SimpleNamespace(),
        )
        self.database = SimpleNamespace(
            provider=db.get('provider') or 'neo4j',
            providers=SimpleNamespace(neo4j=SimpleNamespace(
                uri=os.environ.get('NEO4J_URI') or neo.get('uri') or neo_defaults['uri'],
                username=os.environ.get('NEO4J_USER') or neo.get('username') or neo_defaults['user'],
                password=os.environ.get('NEO4J_PASSWORD') or neo.get('password') or neo_defaults['password'],
                database=os.environ.get('NEO4J_DATABASE') or neo.get('database') or neo_defaults['database'],
            )),
        )
        self.graphiti = SimpleNamespace(
            group_id=owner.configured_group(raw, profile=profile) or owner.DEFAULT_GROUP,
            user_id=os.environ.get('USER_ID') or gr.get('user_id') or 'mcp_user',
            custom_extraction_instructions=gr.get('custom_extraction_instructions'),
            entity_types=gr.get('entity_types') or [],
            edge_types=gr.get('edge_types') or [],
            edge_type_map=gr.get('edge_type_map') or [],
        )
        self.destroy_graph = False
        self.apply_cli_overrides(cli_args)

    def apply_cli_overrides(self, args) -> None:
        llm, emb = self.llm, self.embedder
        llm.provider = getattr(args, 'llm_provider', None) or llm.provider
        emb.provider = getattr(args, 'embedder_provider', None) or emb.provider
        if (emb.provider == 'local') != self._local:
            raise ValueError('The selected embedder requires a matching graph profile')
        llm_settings = self._llm_settings
        llm_config = {**llm_settings, **((llm_settings.get('providers') or {}).get(llm.provider) or {})}
        embedder_settings = self._embedding_settings
        embedding_config = {**embedder_settings, **((embedder_settings.get('providers') or {}).get(emb.provider) or {})}
        llm_endpoint = _api_endpoint(llm_settings, llm.provider, llm=True, local_graph=self._local,
                                     key=getattr(args, 'api_key', None) or owner.env('API_KEY') or '')
        emb_endpoint = _api_endpoint(embedder_settings, emb.provider, llm=False,
                                     key=getattr(args, 'embedder_api_key', None) or owner.env('EMBEDDER_API_KEY') or '')
        setattr(llm.providers, llm.provider, llm_endpoint)
        setattr(emb.providers, emb.provider, emb_endpoint)
        # Legacy readers addressed the built-in local profile's endpoint as openai.
        if llm.provider == 'local':
            llm.providers.openai = llm_endpoint
        if emb.provider == 'local':
            emb.providers.openai = emb_endpoint
        local_llm = self._local and owner.provider_is_local(llm.provider, {'llm': llm_settings})
        llm.model = ((owner.env('LOCAL_LLM_MODEL') if local_llm else None)
                     or owner.env('MODEL') or os.environ.get('MODEL_NAME')
                     or (owner.local_llm_model() if llm.provider == 'local' else None)
                     or owner._unexpanded(llm_config.get('model')) or owner.DEFAULT_API_MODEL)
        llm.small_model = llm_config.get('small_model')
        llm.temperature = llm_config.get('temperature')
        llm.max_tokens = int(llm_config.get('max_tokens') or 4096)
        llm.structured_output_mode = llm_config.get('structured_output_mode') or 'json_schema'
        llm.rerank_max_passages = int(owner.env('RERANK_MAX_PASSAGES') or llm_config.get('rerank_max_passages') or 0)
        local_embedding = local_embedding_settings() if emb.provider == 'local' else {}
        emb.model = (getattr(args, 'embedder_model', None) or owner.env('EMBEDDER_MODEL')
                     or os.environ.get('EMBEDDER_MODEL') or local_embedding.get('model')
                     or embedding_config.get('model') or 'text-embedding-3-small')
        emb.dimensions = int(local_embedding.get('dimensions') or embedding_config.get('dimensions') or 1536)
        input_rate = owner.env('EMBEDDER_INPUT_RATE') or embedding_config.get('input_rate')
        if input_rate is None:
            input_rate = 0.02 if api_billing._official(emb_endpoint.api_url) and emb.model == 'text-embedding-3-small' else 0
        emb.input_rate = float(input_rate)
        for attr, target_obj, key in (
            ('transport', self.server, 'transport'),
            ('host', self.server, 'host'),
            ('port', self.server, 'port'),
            ('tool_profile', self.server, 'tool_profile'),
            ('model', self.llm, 'model'),
            ('small_model', self.llm, 'small_model'),
            ('temperature', self.llm, 'temperature'),
            ('database_provider', self.database, 'provider'),
            ('group_id', self.graphiti, 'group_id'),
            ('user_id', self.graphiti, 'user_id'),
        ):
            val = getattr(args, attr, None)
            if val is not None:
                if attr == 'tool_profile':
                    val = str(val).strip().lower()
                    if val not in ('core', 'full'):
                        raise ValueError(f"Unsupported MCP tool_profile {val!r}; expected 'core' or 'full'")
                setattr(target_obj, key, val)


class GraphitiService:
    """Self-contained Graphiti service container for Wary Engine ingestion and read-only MCP serving."""

    def __init__(self, config: GraphitiConfig | None = None, semaphore_limit: int = SEMAPHORE_LIMIT):
        import asyncio
        self.config = config or GraphitiConfig()
        self.semaphore_limit = semaphore_limit
        self.semaphore = asyncio.Semaphore(semaphore_limit)
        self.client = None
        self.entity_types = None
        self.edge_types = None
        self.edge_type_map = None

    async def initialize(self, *, read_only: bool = False) -> None:
        db = database_driver_config(self.config.database)
        with embedding_init_lock(db['uri'], db['database'], read_only):
            await self._initialize_api(db, read_only)

    async def _initialize_api(self, db_cfg, read_only):
        os.environ['EMBEDDING_DIM'] = str(self.config.embedder.dimensions)
        from graphiti_core import Graphiti
        from graphiti_core.cross_encoder.openai_reranker_client import OpenAIRerankerClient
        from graphiti_core.driver.neo4j_driver import Neo4jDriver
        from graphiti_core.embedder.openai import OpenAIEmbedder, OpenAIEmbedderConfig
        from graphiti_core.llm_client.config import DEFAULT_TEMPERATURE, LLMConfig
        from graphiti_core.llm_client.openai_client import OpenAIClient
        from graphiti_core.llm_client.openai_generic_client import OpenAIGenericClient
        from wary.extract import memory_model

        validate_api_config(self.config)
        registry, expected = await check_api_embeddings(self.config, read_only=read_only)
        llm = self.config.llm
        emb = self.config.embedder
        llm_endpoint, emb_endpoint = selected_endpoint(llm), selected_endpoint(emb)
        import httpx
        from openai import AsyncOpenAI
        from wary.extract import api_transport

        def transport(endpoint, operation=None):
            # Each call has a single attempt. Credentials stay on the selected origin.
            class MeteredHTTP(httpx.AsyncClient):
                async def send(self, request, **options):
                    return await api_transport.send(request, super().send, operation=operation,
                                                    base_url=endpoint.api_url, input_rate=emb.input_rate,
                                                    provider=llm.provider if operation == 'classifier' else emb.provider,
                                                    **options)
            http_client = MeteredHTTP if operation else httpx.AsyncClient
            return AsyncOpenAI(api_key=endpoint.api_key, base_url=endpoint.api_url, max_retries=0,
                               http_client=http_client(trust_env=False, follow_redirects=False, timeout=endpoint.timeout),
                               timeout=endpoint.timeout)

        class BoundedReranker(OpenAIRerankerClient):
            max_passages = llm.rerank_max_passages

            async def rank(self, query, passages):
                if (len(passages) > self.max_passages or len(query) > 500
                        or any(len(p) > 4000 for p in passages)):
                    raise ValueError('API ranking request exceeds its configured candidate or text limit')
                return await super().rank(query, passages)

        class GuardedEmbedder(OpenAIEmbedder):
            async def create(self, input_data):
                texts = [input_data] if isinstance(input_data, str) else list(input_data)
                if len(texts) != 1:
                    raise ValueError('A single embedding requires one text')
                return (await self.create_batch(texts))[0]

            async def create_batch(self, input_data_list):
                texts = input_data_list
                if not all(isinstance(t, str) for t in texts):
                    raise ValueError('Only text embeddings are supported')
                if read_only and (len(texts) != 1 or len(texts[0]) > 500):
                    raise ValueError('Read embedding requires one query of at most 500 characters')
                if not texts:
                    return []
                try:
                    response = await self.client.embeddings.create(model=emb.model, input=texts)
                except Exception as exc:
                    if isinstance(exc.__cause__, api_transport.BudgetRefusal):
                        raise exc.__cause__ from None
                    raise
                vectors = [row.embedding[:emb.dimensions] for row in response.data]
                if len(vectors) != len(texts) or any(len(v) != emb.dimensions for v in vectors):
                    raise ValueError('Provider returned incompatible embeddings')
                return vectors

        from contextlib import AsyncExitStack
        async with AsyncExitStack() as resources:
            llm_http = await resources.enter_async_context(transport(llm_endpoint))
            emb_http = await resources.enter_async_context(transport(emb_endpoint, 'embeddings'))
            classifier_http = await resources.enter_async_context(transport(llm_endpoint, 'classifier'))
            if api_billing._official(llm_endpoint.api_url):
                from functools import partial
                classifier_http.chat.completions.create = partial(classifier_http.chat.completions.create,
                                                                   service_tier='default')
            llm_conf = LLMConfig(api_key=llm_endpoint.api_key, model=llm.model, base_url=llm_endpoint.api_url,
                                 temperature=llm.temperature if llm.temperature is not None else DEFAULT_TEMPERATURE,
                                 max_tokens=llm.max_tokens, small_model=llm.small_model)
            if llm_endpoint.protocol == 'responses':
                llm_client = OpenAIClient(config=llm_conf, client=llm_http, max_tokens=llm.max_tokens)
            else:
                llm_client = OpenAIGenericClient(config=llm_conf, client=llm_http, max_tokens=llm.max_tokens,
                                                 structured_output_mode=llm.structured_output_mode)
            cross_encoder = BoundedReranker(client=classifier_http, config=LLMConfig(
                api_key=llm_endpoint.api_key, model=llm.small_model or llm.model, base_url=llm_endpoint.api_url))
            embedder = GuardedEmbedder(client=emb_http, config=OpenAIEmbedderConfig(
                embedding_model=emb.model, embedding_dim=emb.dimensions, api_key=emb_endpoint.api_key,
                base_url=emb_endpoint.api_url))
            driver_cls = _read_only_neo4j_driver(Neo4jDriver) if read_only else Neo4jDriver
            uri, database = canonical_target(db_cfg['uri'], db_cfg['database'])
            driver = driver_cls(uri=uri, user=db_cfg['user'], password=db_cfg['password'], database=database)
            resources.push_async_callback(driver.close)
            client = Graphiti(graph_driver=driver, llm_client=llm_client, embedder=embedder,
                              cross_encoder=cross_encoder, max_coroutines=self.semaphore_limit)
            if not read_only:
                await _await_writer_indexes(client)
                if not registry.exists():
                    registry.parent.mkdir(parents=True, exist_ok=True)
                    temp = registry.with_suffix('.tmp')
                    temp.write_text(json.dumps(expected), encoding='utf-8')
                    temp.replace(registry)
            memory_model.apply(self)
            client.close = resources.pop_all().aclose
            self.client = client

    async def get_client(self):
        if self.client is None:
            await self.initialize()
        if self.client is None:
            raise RuntimeError('Failed to initialize Graphiti client')
        return self.client
