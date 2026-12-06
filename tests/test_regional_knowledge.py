from live_tools import execute, bundle_setup
from pathlib import Path
from types import SimpleNamespace

import pytest

from projects_hub.live_adapter import ProjectsHubLiveAdapter
from projects_hub.live_resources import ConversationScope
from projects_hub.regional_knowledge import (
    KNOWLEDGE_CODEC,
    RegionalKnowledgeAdapter,
    RegionalKnowledgeContractError,
    RegionalKnowledgeUnavailable,
    normalize_knowledge_search,
)
from projects_hub.store import DurableStore, StoreError


def v2(value, context=None):
    return dict(codec=KNOWLEDGE_CODEC,request_id=context.request_id if context else 'fixture-read',
        turn_generation=context.turn_generation if context else 0,status='ok' if value.get('mode')=='hybrid' else 'degraded',
        reason=None if value.get('mode')=='hybrid' else 'lexical_only',min_data_seq=context.min_data_seq if context else 0,
        observed_data_seq=5,observed_projection_seq=5,prior_write_pending=False,context_gap=False,
        continuation=None,**value)


class KnowledgeProvider:
    def __init__(self, result=None, error=None):
        self.result = result or {
            "mode": "hybrid",
            "evidence": [
                {
                    "id": "chunk-1",
                    "title": "Кёнигсберг. Источник",
                    "text": "Подтверждённый фрагмент из источника.",
                    "url": "https://knowledge.example/evidence/chunk-1",
                    "metadata": {
                        "document_id": "doc-1",
                        "pages": ["12", "13"],
                        "illustrations": [{"illustration_id": "ill-1"}],
                        "footnotes": [{"region_id": "foot-1"}],
                    },
                }
            ],
        }
        self.error = error
        self.calls = []

    async def search_evidence(
        self,
        *,
        query,
        actor_sub,
        workspace_id,
        max_evidence,
        context,
    ):
        self.calls.append(
            {
                "query": query,
                "actor_sub": actor_sub,
                "workspace_id": workspace_id,
                "max_evidence": max_evidence,
            }
        )
        if self.error is not None:
            raise self.error
        return v2(self.result,context)


def _live_context(tmp_path: Path, factory=None):
    store = DurableStore(tmp_path)
    boot = store.ensure_dev_workspace("Knowledge")
    actor_id = boot["actor"]["id"]
    workspace_id = boot["workspace"]["id"]
    project_id = boot["projects"][0]["id"]
    conversation = store.create_conversation(actor_id, workspace_id, project_id)
    binding = ConversationScope(
        workspace_id,
        actor_id,
        conversation["id"],
    ).resource_binding()
    adapter = ProjectsHubLiveAdapter(
        store,
        regional_knowledge_factory=factory,
    )
    initialized = adapter.initialize(
        resource_id=binding,
        actor={"subject": actor_id, "tenant_id": workspace_id},
        model="gemini-3.8-live",
        conversation_id=conversation["id"],
    )
    session = SimpleNamespace(state=initialized["state"])
    return store, actor_id, workspace_id, adapter, initialized, session


def test_knowledge_result_preserves_evidence_provenance():
    value = normalize_knowledge_search(
        v2({
            "mode": "lexical_degraded",
            "evidence": [
                {
                    "id": "chunk-1",
                    "title": "Источник",
                    "text": "Факт.",
                    "url": "https://knowledge.example/evidence/chunk-1",
                    "metadata": {
                        "document_id": "doc-1",
                        "pages": ["42"],
                        "illustrations": [{"illustration_id": "ill-42"}],
                    },
                }
            ],
        }),
        max_evidence=3,
    )
    assert value["mode"] == "lexical_degraded"
    assert value["evidence"][0]["metadata"]["document_id"] == "doc-1"
    assert value["evidence"][0]["metadata"]["pages"] == ["42"]
    assert value["evidence"][0]["metadata"]["illustrations"] == [
        {"illustration_id": "ill-42"}
    ]


@pytest.mark.parametrize(
    "payload",
    [
        {
            "mode": "hybrid",
            "evidence": [
                {
                    "id": "chunk",
                    "title": "Source",
                    "text": "Evidence",
                    "url": "http://knowledge.example/evidence/chunk",
                }
            ],
        },
        {"mode": "hybrid", "evidence": [], "unexpected": True},
        {
            "mode": "hybrid",
            "evidence": [
                {
                    "id": "chunk",
                    "title": "Source",
                    "text": "x" * 8001,
                    "url": "https://knowledge.example/evidence/chunk",
                }
            ],
        },
    ],
)
def test_knowledge_result_rejects_untrusted_or_unbounded_shapes(payload):
    with pytest.raises(RegionalKnowledgeContractError):
        normalize_knowledge_search(v2(payload), max_evidence=3)


@pytest.mark.asyncio
async def test_live_knowledge_tool_is_absent_without_user_delegation(tmp_path: Path):
    store, _actor_id, _workspace_id, adapter, initialized, session = _live_context(
        tmp_path
    )
    try:
        names = {
            item["name"] for item in initialized["configuration"]["functions"]
        }
        assert "knowledge_search" not in names
        assert initialized["response"]["regional_knowledge_enabled"] is False

        with pytest.raises(StoreError) as raised:
            await execute(adapter,
                session,
                {
                    "name": "knowledge_search",
                    "args": {"query": "Кафедральный собор"},
                },
            )
        assert raised.value.code == "TOOL_NOT_AVAILABLE"
    finally:
        store.close()


@pytest.mark.asyncio
async def test_live_knowledge_tool_uses_current_actor_workspace_and_evidence(
    tmp_path: Path,
):
    provider = KnowledgeProvider()
    holder = {}

    def factory(actor_id, workspace_id):
        holder["actor_id"] = actor_id
        holder["workspace_id"] = workspace_id
        return RegionalKnowledgeAdapter(
            provider=provider,
            actor_sub=actor_id,
            workspace_id=workspace_id,
        )

    store, actor_id, workspace_id, adapter, initialized, session = _live_context(
        tmp_path,
        factory,
    )
    try:
        names = {
            item["name"] for item in initialized["configuration"]["functions"]
        }
        selected, _ = bundle_setup(adapter, initialized, "knowledge")
        names = {item["name"] for item in selected["functions"]}
        assert "knowledge_search" in names
        assert initialized["response"]["regional_knowledge_enabled"] is True

        result = await execute(adapter,
            session,
            {
                "name": "knowledge_search",
                "args": {
                    "query": "  история Кафедрального собора  ",
                    "max_evidence": 99,
                },
            },
        )
        assert holder == {
            "actor_id": actor_id,
            "workspace_id": workspace_id,
        }
        assert provider.calls == [
            {
                "query": "  история Кафедрального собора  ",
                "actor_sub": actor_id,
                "workspace_id": workspace_id,
                "max_evidence": 5,
            }
        ]
        assert result["evidence"][0]["metadata"]["pages"] == ["12", "13"]
        assert result["evidence"][0]["url"].startswith("https://")
    finally:
        store.close()


def test_live_knowledge_factory_cannot_cross_actor_boundary(tmp_path: Path):
    provider = KnowledgeProvider()

    def wrong_actor(_actor_id, workspace_id):
        return RegionalKnowledgeAdapter(
            provider=provider,
            actor_sub="someone-else",
            workspace_id=workspace_id,
        )

    store = DurableStore(tmp_path)
    try:
        boot = store.ensure_dev_workspace("Knowledge")
        actor_id = boot["actor"]["id"]
        workspace_id = boot["workspace"]["id"]
        project_id = boot["projects"][0]["id"]
        conversation = store.create_conversation(
            actor_id,
            workspace_id,
            project_id,
        )
        binding = ConversationScope(
            workspace_id,
            actor_id,
            conversation["id"],
        ).resource_binding()
        adapter = ProjectsHubLiveAdapter(
            store,
            regional_knowledge_factory=wrong_actor,
        )
        with pytest.raises(StoreError) as raised:
            adapter.initialize(
                resource_id=binding,
                actor={"subject": actor_id, "tenant_id": workspace_id},
                model="gemini-3.8-live",
                conversation_id=conversation["id"],
            )
        assert raised.value.code == "FORBIDDEN"
    finally:
        store.close()


@pytest.mark.asyncio
async def test_knowledge_provider_failure_degrades_only_capability(tmp_path: Path):
    provider = KnowledgeProvider(error=RuntimeError("dependency down"))

    def factory(actor_id, workspace_id):
        return RegionalKnowledgeAdapter(
            provider=provider,
            actor_sub=actor_id,
            workspace_id=workspace_id,
        )

    store, _actor_id, _workspace_id, adapter, _initialized, session = _live_context(
        tmp_path,
        factory,
    )
    try:
        with pytest.raises(StoreError) as raised:
            await execute(adapter,
                session,
                {
                    "name": "knowledge_search",
                    "args": {"query": "история"},
                },
            )
        assert raised.value.code == "KNOWLEDGE_UNAVAILABLE"
        assert store.list_projects(
            session.state["actor_id"],
            session.state["workspace_id"],
        )
    finally:
        store.close()


@pytest.mark.asyncio
async def test_p3_mira_declarations_and_scoped_search_fetch_share_current_live_context(tmp_path):
    from projects_hub.regional_knowledge import RegionalKnowledgeInputError
    from projects_hub.live_adapter import _functions, _LONG_RUNNING_FUNCTIONS
    from projects_hub.live_capabilities import BUNDLES
    from uuid import UUID
    names={d['name']:d for d in _functions(regional_knowledge=True)}
    assert set(BUNDLES['knowledge'])=={'knowledge_search','knowledge_fetch'}
    assert 'knowledge_fetch' in _LONG_RUNNING_FUNCTIONS
    assert 'document_ids' in names['knowledge_search']['parameters']['properties']
    assert set(names['knowledge_fetch']['parameters']['properties']) >= {'id','source_id','page_start','page_end'}

    class P3(KnowledgeProvider):
        def __init__(self):
            super().__init__();self.scopes=[];self.fetches=[]
        async def search_evidence(self,*,query,actor_sub,workspace_id,max_evidence,context,document_ids=None):
            self.scopes.append((actor_sub,workspace_id,document_ids))
            return v2(self.result,context)
        async def fetch_evidence(self,*,actor_sub,workspace_id,context,max_evidence,
                                 id=None,source_id=None,page_start=None,page_end=None,after_ordinal=None):
            self.fetches.append((actor_sub,workspace_id,id,source_id,page_start,page_end))
            return v2(self.result,context)
    provider=P3()
    store,actor,workspace,adapter,initialized,session=_live_context(tmp_path,
        lambda a,w:RegionalKnowledgeAdapter(provider,a,w))
    source='00000000-0000-0000-0000-000000000001'
    try:
        selected,_=bundle_setup(adapter,initialized,'knowledge')
        assert {'knowledge_search','knowledge_fetch'} <= {item['name'] for item in selected['functions']}
        searched=await execute(adapter,session,{'name':'knowledge_search',
            'args':{'query':'Какая книга?','document_ids':[source]}})
        fetched=await execute(adapter,session,{'name':'knowledge_fetch',
            'args':{'source_id':source,'page_start':2,'page_end':4}})
        assert searched['status']=='ok' and fetched['status']=='ok'
        assert provider.scopes==[(actor,workspace,[source])]
        assert provider.fetches==[(actor,workspace,None,source,2,4)]
        assert fetched['evidence'][0]['title']=='Кёнигсберг. Источник'
        with pytest.raises(StoreError) as rejected:
            await execute(adapter,session,{'name':'knowledge_fetch',
                'args':{'source_id':source,'page_start':1,'page_end':10}})
        assert rejected.value.code=='INVALID_ARGUMENT'
    finally:
        store.close()

def test_p1b_rule_is_emitted_once_in_actual_mira_knowledge_instructions(tmp_path):
    """The real authorized capability transition must pass P1b to Mira, not only declare it."""
    provider = KnowledgeProvider()
    store, _actor, _workspace, adapter, initialized, _session = _live_context(
        tmp_path,
        lambda actor, workspace: RegionalKnowledgeAdapter(provider, actor, workspace),
    )
    marker = "Не добавляй в ответ детали, отсутствующие в прочитанных фрагментах"
    try:
        # Core startup is deliberately small; knowledge instructions appear on activation.
        assert marker not in initialized["configuration"]["system_instruction"]
        emitted, _ = bundle_setup(adapter, initialized, "knowledge")
        instructions = emitted["system_instruction"]
        names = {tool["name"] for tool in emitted["functions"]}
        assert {"knowledge_search", "knowledge_fetch"} <= names
        assert "# REGIONAL KNOWLEDGE" in instructions
        assert instructions.count(marker) == 1
        assert "современные названия мест" in instructions
        assert "за пределами цитируемых источников" in instructions
        # One product-owned rule in the issued overlay; no duplicated tool guidance.
        assert all(marker not in tool["description"] for tool in emitted["functions"])
    finally:
        store.close()


def test_metadata_keeps_scalar_leaves_in_deepest_allowed_container():
    from projects_hub.regional_knowledge import _bounded_metadata

    metadata = {"source_provenance": {"catalog": {"catalog": {
        "identifiers": [{"type": "isbn", "value": "fixture-isbn"}]
    }}}}
    assert _bounded_metadata(metadata) == metadata
    metadata["source_provenance"]["catalog"]["catalog"]["identifiers"][0]["value"] = {"extra": "nested"}
    with pytest.raises(RegionalKnowledgeContractError, match="knowledge_metadata_too_deep"):
        _bounded_metadata(metadata)
