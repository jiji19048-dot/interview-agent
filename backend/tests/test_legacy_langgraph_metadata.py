from app.agent.runtime.collection_groupchat import legacy_langgraph_metadata


def test_legacy_langgraph_is_explicitly_compatibility_only():
    value=legacy_langgraph_metadata()
    assert value['status']=='archived_read_only'
    assert value['new_dispatch_allowed'] is False
