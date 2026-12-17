"""Read the source question immediately preceding a cited user decision."""
import hashlib
import json

from wary.intake import owner
from wary.recall.hook_retrieve import SOURCE_RECALL_EXCERPT
from wary.recall.node_reads import episode_before, published_episode


# The records projector writes a publication's new episodes with one indexed creation time.
# Its names carry offsets in the rendered dialogue, with two newlines between messages.
# Require both facts. Chronological neighbors alone can straddle a withdrawal or a fork.
QUESTION_QUERY = owner.schema_text("""
UNWIND $replies AS r
MATCH (a:Episodic {group_id: $group, uuid: r.episode})
WHERE a.wary_source_ref = r.source AND a.wary_conversation_id <> ''
  AND a.wary_actor_role = 'user' AND a.wary_screen_status = 'screen_passed'
  AND a.content = a.wary_actor + ': ' + r.reply AND a.name STARTS WITH r.prefix
  AND a.valid_at IS NOT NULL AND """) + episode_before('a') + ' AND ' + published_episode('a') + owner.schema_text("""
MATCH (q:Episodic) USING INDEX q:Episodic(created_at)
WHERE q.created_at = a.created_at AND q.group_id = $group
  AND q.wary_source_ref = r.source AND q.wary_conversation_id = a.wary_conversation_id
  AND q.wary_actor_role = 'assistant' AND q.wary_screen_status = 'screen_passed'
  AND q.name STARTS WITH r.prefix AND q.content STARTS WITH q.wary_actor + ': '
  AND q.content ENDS WITH '?' AND size(q.content) <= $excerpt
  AND q.valid_at IS NOT NULL AND [q.valid_at.epochSeconds, q.valid_at.nanosecond]
                            <= [a.valid_at.epochSeconds, a.valid_at.nanosecond]
  AND toInteger(split(q.name, ':')[-2]) + size(q.content) + 2 = toInteger(split(a.name, ':')[-2])
  AND """) + published_episode('q') + owner.schema_text("""
RETURN r.edge AS edge, q.uuid AS episode, q.wary_actor AS speaker,
       substring(q.content, size(q.wary_actor) + 2) AS question, r.reply AS reply,
       q.wary_native_metadata AS question_native, a.wary_native_metadata AS reply_native
""")


async def read_questions(driver, group, edges, before):
    replies = []
    for edge in edges:
        a = edge.attributes
        if (edge.name != 'DECISION' or not owner.is_owner_role(a.get(owner.prop('actor_role')))
                or a.get(owner.prop('stance')) not in ('stated', 'adopted')):
            continue
        evidence = json.loads(a.get(owner.prop('evidence')) or '[]')
        if len(evidence) != 1 or not a.get(owner.prop('source_ref')):
            continue
        e = evidence[0]
        if (e.get('match') == 'exact' and e.get('role') == 'user' and e.get('episode')
                and 0 < len(e.get('quote') or '') <= SOURCE_RECALL_EXCERPT):
            source = hashlib.sha256(a[owner.prop('source_ref')].encode()).hexdigest()
            replies.append(dict(edge=edge.uuid, episode=e['episode'], reply=e['quote'],
                                source=source, prefix=owner.EP_PREFIX + source + ':'))
    if not replies:
        return {}
    rows, _, _ = await driver.execute_query(QUESTION_QUERY, group=group, before=before, replies=replies,
                                             excerpt=SOURCE_RECALL_EXCERPT, routing_='r')
    questions = {}
    for row in rows:
        edge = row['edge']
        if edge in questions:
            questions[edge] = None  # ambiguous source position
            continue
        questions[edge] = None
        try:
            prior = json.loads(row['question_native'] or '{}')
            answer = json.loads(row['reply_native'] or '{}')
        except (TypeError, ValueError):
            continue
        if not isinstance(prior, dict) or not isinstance(answer, dict):
            continue
        if any(answer.get(parent) and answer[parent] != prior.get(key)
               for parent, key in (('parent_message_id', 'id'), ('parent_node_id', 'native_node_id'))):
            continue
        questions[edge] = {key: row[key] for key in ('episode', 'speaker', 'question', 'reply')}
    return {edge: q for edge, q in questions.items() if q}


def exchange(question):
    return f"Assistant asked: {question['question']}\nUser replied: {question['reply']}"
