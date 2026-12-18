import pytest
from afu_context_compact import CompressionInput
from afu_context_core import ContextArtifact, ContextItem, SourceRef
from afu_context_compact.compression_prompt import COMPRESSION_PROMPT
from afu_context_compact.prompt import build_compact_prompt, build_prefix_compact_prompt
from afu_context_compact.cc_prompt import CC_NATIVE_COMPACT_PROMPT, build_cc_compact_prompt
from afu_context_compact.coding_prompt import build_coding_compact_prompt


def request(items=True):
    src=SourceRef(provider='fixture',source_id='s')
    return CompressionInput(items=[ContextItem(id='new',kind='user',content='New correction: use port 4444.',source=src)] if items else [],previous_artifacts=[ContextArtifact(id='old',kind='summary',content='Keep original constraint: never publish.',source=src)],available_tokens=10000,query='CURRENT_QUERY_MUST_NOT_LEAK',metadata={'arbitrary':'SECRET_METADATA'})

@pytest.mark.parametrize('items',[True,False])
def test_one_policy_preserves_previous_state_and_scope(items):
    r=request(items); text=build_compact_prompt(r)
    assert text.startswith(COMPRESSION_PROMPT)
    assert CC_NATIVE_COMPACT_PROMPT==COMPRESSION_PROMPT
    assert build_cc_compact_prompt(r)==text==build_coding_compact_prompt(r)
    assert 'never publish' in text
    assert ('port 4444' in text)==items
    assert r.query not in text and 'SECRET_METADATA' not in text
    prefix=build_prefix_compact_prompt(r)
    assert prefix.startswith(COMPRESSION_PROMPT) and 'never publish' in prefix
    assert 'port 4444' not in prefix  # Supplied as host-native messages, not duplicated.

@pytest.mark.parametrize('has_items',[True,False])
async def test_real_worker_bridge_passes_previous_summary(monkeypatch,tmp_path,has_items):
    import afu_context.local_worker as worker
    from afu_protocol_adapters.providers.openai_compressor import OpenAICompatibleCompressor
    monkeypatch.setenv('AFU_HOST_SUMMARY_URL','http://127.0.0.1/fixture')
    monkeypatch.setenv('AFU_HOST_SUMMARY_TOKEN','fixture')
    monkeypatch.setenv('AFU_STATE_DIR',str(tmp_path))
    monkeypatch.setattr(worker,'build_default_plugin',lambda **kw:kw['compressor'])
    seen=[]
    def complete(self,prompt,ids=None,observation_id=None):
        seen.append((prompt,ids,observation_id));return '<summary>Keep constraint and correction.</summary>'
    monkeypatch.setattr(OpenAICompatibleCompressor,'_complete',complete)
    output=await worker.create_plugin().compress(request(has_items))
    assert seen[0][0].startswith(COMPRESSION_PROMPT) and 'never publish' in seen[0][0]
    assert seen[0][1]==(['new'] if has_items else [])
    assert output.content=='Summary:\nKeep constraint and correction.'
    assert output.metadata['observation_id']==seen[0][2] and len(seen[0][2])==24
