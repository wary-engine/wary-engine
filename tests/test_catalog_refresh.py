import asyncio
import os
import unittest
from unittest.mock import AsyncMock, Mock, patch

from wary.recall import node_reads


class CatalogRefreshTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.group = 'wary-dev-catalog-refresh'
        self.addCleanup(node_reads.invalidate_catalog, self.group)
        self.clock = self.enterContext(patch.object(node_reads, 'time'))
        self.clock.monotonic.return_value = 0
        self.enterContext(patch.dict(os.environ, WARY_ENTITY_CATALOG_TTL='300',
                                     WARY_ENTITY_CATALOG_WATERMARK_TTL='15',
                                     WARY_ENTITY_CATALOG_REFRESH_WAIT='5'))
        self.entity = dict(uuid='entity-1', name='Lantern Exhibit', labels=['Entity', 'Project'], aliases=[])
        self.full_loads = 0

    def query_rows(self, query, *, group, **kwargs):
        self.assertEqual(group, self.group)
        if query == node_reads.CATALOG_WATERMARK_QUERY:
            return [dict(entity_count=1, episode_count=2, edge_count=1)]
        self.assertEqual(query, node_reads.CATALOG_LOAD_QUERY)
        self.full_loads += 1
        return [dict(self.entity)]

    async def test_reader_refreshes_property_edits_at_full_ttl(self):
        driver = Mock(_wary_catalog_enabled=True)
        driver.execute_query = AsyncMock(side_effect=lambda *a, **kw: (self.query_rows(*a, **kw), None, None))

        async def read_alias():
            result = await node_reads.resolve_nodes(driver, self.group, ['Lantern'])
            return result['results'][0]['match_count']

        self.assertEqual(await read_alias(), 0)
        self.entity['aliases'] = ['Lantern']
        self.clock.monotonic.return_value = 290
        self.assertEqual(await read_alias(), 0)
        self.clock.monotonic.return_value = 300
        self.assertEqual(await read_alias(), 1)
        self.assertEqual(self.full_loads, 2)

    def test_gallery_refreshes_property_edits_at_full_ttl(self):
        session = Mock()
        session.run.side_effect = lambda *a, **kw: Mock(data=lambda: self.query_rows(*a, **kw))

        def read_alias():
            catalog = node_reads.sync_catalog_for_group(session, self.group)
            return catalog.resolve_nodes(['Lantern'])[0]['match_count']

        self.assertEqual(read_alias(), 0)
        self.entity['aliases'] = ['Lantern']
        self.clock.monotonic.return_value = 290
        self.assertEqual(read_alias(), 0)
        self.clock.monotonic.return_value = 300
        self.assertEqual(read_alias(), 1)
        self.assertEqual(self.full_loads, 2)

    async def test_concurrent_reader_reuses_refresh_and_keeps_groups_separate(self):
        other = 'wary-dev-second-catalog'
        self.addCleanup(node_reads.invalidate_catalog, other)
        started, release = asyncio.Event(), asyncio.Event()

        async def execute(query, *, group, **kwargs):
            if group == self.group:
                if query == node_reads.CATALOG_LOAD_QUERY and self.full_loads == 1:
                    started.set()
                    await release.wait()
                return self.query_rows(query, group=group), None, None
            if query == node_reads.CATALOG_WATERMARK_QUERY:
                return [dict(entity_count=0, edge_count=0, episode_count=0)], None, None
            return [], None, None

        driver = Mock(_wary_catalog_enabled=True)
        driver.execute_query = execute
        await node_reads.catalog_for_group(driver, self.group)
        self.entity['aliases'] = ['Lantern']
        self.clock.monotonic.return_value = 300
        refreshing = asyncio.create_task(node_reads.catalog_for_group(driver, self.group))
        try:
            await asyncio.wait_for(started.wait(), 2)
            stale = await node_reads.catalog_for_group(driver, self.group)
            self.assertEqual(stale.resolve_nodes(['Lantern'])[0]['match_count'], 0)
            separate = await node_reads.catalog_for_group(driver, other)
            self.assertEqual(separate.entities, [])
        finally:
            release.set()
        fresh = await refreshing
        self.assertEqual(fresh.resolve_nodes(['Lantern'])[0]['match_count'], 1)
        self.assertEqual(self.full_loads, 2)
