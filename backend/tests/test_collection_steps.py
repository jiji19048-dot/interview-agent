import os
from pathlib import Path
import subprocess
import sys


def test_application_import_and_new_collection_do_not_import_legacy_graph():
    code='''
import importlib.abc,sys
class BlockLegacy(importlib.abc.MetaPathFinder):
    def find_spec(self,fullname,path=None,target=None):
        if fullname=='langgraph' or fullname.startswith('langgraph.'):
            raise ImportError('Legacy graph import forbidden: '+fullname)
sys.meta_path.insert(0,BlockLegacy())
from app.main import create_app
from app.agent.runtime.collection_groupchat import CollectionGroupChatWorkflow
from app.agent.collection_steps import CollectionSteps
assert issubclass(CollectionGroupChatWorkflow,CollectionSteps)
'''
    result=subprocess.run([sys.executable,'-c',code],capture_output=True,text=True,encoding='utf-8',errors='replace')
    assert result.returncode==0,result.stderr
