"""Scenario Runner regression tests."""
import tempfile
from pathlib import Path
from core.scenarios import ScenarioRunner, ScenarioStore

def main():
    with tempfile.TemporaryDirectory() as td:
        store=ScenarioStore(Path(td))
        scenario={"name":"基础通信","steps":[{"type":"command","command":"demo","args":{}},{"type":"assert","check":"equals","path":"connected","value":True},{"type":"delay","ms":0}]}
        assert store.save(scenario)["steps"]==3 and store.get("基础通信")["name"]=="基础通信"
        assert store.list()[0]["steps"]==3
        try: store.save({"name":"../escape","steps":[{"type":"delay","ms":0}]}); raise AssertionError("path traversal")
        except ValueError: pass
        for bad in ({"name":"x","steps":[]},{"name":"x","steps":[{"type":"delay","ms":30001}]},{"name":"x","steps":[{"type":"shell"}]}):
            try: store.validate(bad); raise AssertionError("invalid scenario accepted")
            except ValueError: pass
        calls=[]
        def call(cmd,args): calls.append(cmd); return {"ok":True,"result":{"connected":True}}
        runner=ScenarioRunner(call); result=runner.run(scenario)
        assert result["ok"] and result["completed"]==3 and calls==["demo"]
        fail=runner.run({"name":"fail","steps":[{"type":"command","command":"demo","args":{}},{"type":"assert","check":"truthy","path":"missing"}]})
        assert not fail["ok"] and fail["failed_step"]==1
    print("check_scenarios: PASS")
if __name__=="__main__": main()
