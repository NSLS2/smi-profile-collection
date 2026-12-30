"""The login and proposal records of nslsii 0.14, with its real code over a stand-in Redis and API."""

import ast
import importlib
import importlib.util
import os
from pathlib import Path
import tomllib
from types import SimpleNamespace

from bluesky import RunEngine
from nslsii.utils import md_redis_prefix
import pytest
from redis_json_dict import RedisJSONDict

from smi_beamline.plans.workstation import switch_proposal

sync = importlib.import_module("nslsii.sync_experiment.sync_experiment")  # the package has a function of that name
ROOT = Path(__file__).parents[2]
PROPOSALS = {n: dict(proposal_id=n, title=f"T{n}", type="GU", instruments=["SMI"], cycles=["2026-3"],
                     users=[dict(first_name="A", last_name=n, is_pi=True)]) for n in ("111111", "222222", "333333")}


class Redis(dict):
    def scan_iter(self, match):
        return [k.encode() for k in list(self) if k.startswith(match.removesuffix("*"))]

    def set(self, key, value):
        self[key] = value

    def delete(self, *keys):
        for key in keys:
            self.pop(key, None)

    def pipeline(self):
        return SimpleNamespace(set=self.set, execute=lambda: None)


@pytest.fixture
def login(monkeypatch):
    """Someone who logged in for two of the three proposals."""
    redis = Redis()
    monkeypatch.setenv("BEAMLINE_ACRONYM", "SMI")
    monkeypatch.setenv("ENDSTATION_ACRONYM", "")
    monkeypatch.setattr(sync, "open_redis_service", lambda service, endstation=None: redis)

    def get(path):
        reply = {"/v1/facility/nsls2/cycles/current": dict(cycle="2026-3")}.get(path)
        if reply is None and "commissioning" in path:
            reply = dict(commissioning_proposals=[])
        if reply is None:
            reply = dict(proposal=dict(PROPOSALS[path.rsplit("/", 1)[1]]))
        return SimpleNamespace(json=lambda: reply, raise_for_status=lambda: None)
    monkeypatch.setattr(sync, "facility_api_client", SimpleNamespace(get=get))
    engine = RunEngine(RedisJSONDict(redis, md_redis_prefix("SMI", "")))
    engine.md.update(dict(data_sessions_authorized=["pass-111111", "pass-222222"], data_session="pass-111111",
                          username="someone", cycle="2026-3", proposal=dict(proposal_id="111111"), project_name="p"))
    from smi_beamline.plans import config
    monkeypatch.setattr(config, "RE", engine)
    return SimpleNamespace(engine=engine, swap=config.proposal_swap, redis=redis)


def test_switching_is_seen_by_the_running_engine(login):
    records = login.engine.md
    switch_proposal(login.engine, "pass-222222", login.swap, wait=0)
    assert login.engine.md is records and records["data_session"] == "pass-222222"
    assert records["proposal"]["pi_name"] == "A 222222" and records["tiled_access_tags"] == ["pass-222222"]
    assert all(k.startswith("smi-md-") for k in login.redis)


def test_a_proposal_not_named_at_login_changes_nothing(login):
    before = dict(login.redis)
    with pytest.raises(ValueError, match="has not been authorized"):
        switch_proposal(login.engine, "pass-333333", login.swap, wait=0)
    assert login.redis == before


def test_every_way_in_uses_the_same_keys():
    env = tomllib.loads((ROOT / "pixi.toml").read_text())["activation"]["env"]
    startup = (ROOT / "startup" / "startup.py").read_text()
    assert md_redis_prefix(env["BEAMLINE_ACRONYM"], env["ENDSTATION_ACRONYM"]) == "smi-md-"
    for name in ("BEAMLINE_ACRONYM", "ENDSTATION_ACRONYM"):
        assert f'os.environ["{name}"] = "{env[name]}"' in startup.split("nslsii.configure_base(")[0]


def test_records_are_copied_there_and_back():
    spec = importlib.util.spec_from_file_location("copy_re_metadata", ROOT / "scripts" / "copy_re_metadata.py")
    script = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(script)
    redis = Redis()
    old, new = RedisJSONDict(redis, script.OLD), RedisJSONDict(redis, script.NEW)
    old.update(dict(scan_id=100, data_session="pass-1", proposal=dict(a=1), stray=1))
    keys = {"scan_id", "data_session", "proposal"}
    assert set(script.copy(old, new, keys, write=False)) == keys and not list(new)
    script.copy(old, new, keys, write=True)
    assert dict(new) == dict(scan_id=100, data_session="pass-1", proposal=dict(a=1))
    assert not script.copy(old, new, keys, write=True)
    new["scan_id"] = 140
    script.copy(new, old, keys, write=True)
    assert old["scan_id"] == 140 and old["stray"] == 1
    old["scan_id"] = 120
    script.copy(old, new, keys, write=True)
    assert new["scan_id"] == 140  # never used twice
    new["only_here"] = 1
    script.remove(new, old, keys | {"only_here"})
    assert dict(new) == {"only_here": 1} and old["scan_id"] == 120


@pytest.mark.parametrize("md, tags", [({}, []), ({"data_session": "pass-1", "cycle": "c"}, ["pass-1"])])
def test_startup_opens_without_a_login(md, tags):
    tree = ast.parse((ROOT / "startup" / "startup.py").read_text())
    wanted = [n for n in tree.body if any(w in ast.unparse(n).split("\n")[0] for w in (
        "if not RE.md.get('data_session')", "assets_path =", "RE.md['tiled_access_tags'] ="))]
    assert len(wanted) == 3
    names = dict(RE=SimpleNamespace(md=dict(md)), os=os)
    exec(compile(ast.Module(body=wanted, type_ignores=[]), "startup", "exec"), names)
    assert names["RE"].md["tiled_access_tags"] == tags
