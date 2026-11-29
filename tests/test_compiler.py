import os
import base64
import io
import json
import subprocess
import sys
import zipfile
from types import SimpleNamespace

import pytest

from ansiroll.compiler import (
    _accelerated_only_actions,
    _build_bundles,
    _deterministic_zip,
    _encode_rendered,
    _mark_required_accelerators,
    _render_source,
    _specialize_accelerators,
)
from ansiroll.loader import _classify_accelerator
from ansiroll.loader import _resolved_play_vars


def _module_zip(entries):
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, body in entries.items():
            archive.writestr(name, body)
    return base64.b64encode(out.getvalue()).decode("ascii")


@pytest.mark.parametrize(("hostname", "injected"), [
    ("localhost", {}),
    ("node.example.test", {}),
    ("192.0.2.7", {}),
    ("127.000.000.001", {}),
    ("::ffff:192.0.2.7", {}),
    ("::ffff:192.0.2.7%eth.1", {}),
    ("{{ 2 + 2 }}.example.test", {}),
    ("", {}),
    ("launcher.example.test", {"inventory_hostname": "selected.example.test"}),
    ("node.example.test", {"inventory_hostname_short": "alias", "group_names": ["workers", "blue"]}),
    ("node.example.test", {"inventory_hostname_short": "", "group_names": []}),
])
def test_standalone_tasks_receive_inventory_magic(tmp_path, hostname, injected):
    import socket

    from ansible.inventory.host import Host
    from ansiroll import compile_playbook

    playbook = tmp_path / "play.yml"
    playbook.write_text("""- hosts: all
  gather_facts: false
  tasks:
    - debug:
        msg:
          name: '{{ inventory_hostname }}'
          short: '{{ inventory_hostname_short }}'
          groups: '{{ group_names }}'
""")
    compiled = tmp_path / "compiled.py"
    compiled.write_text(compile_playbook(str(playbook))[0])
    env = dict(os.environ, ANSIROLL_HOST=hostname, ANSIROLL_RAW="1")
    env.pop("ANSIROLL_EXTRA_VARS", None)
    env.pop("ANSIROLL_VARS_FILE", None)
    command = [sys.executable, str(compiled)]
    if injected:
        runner = ("import json, runpy, sys; runpy.run_path(sys.argv[1], run_name='__main__', "
                  "init_globals={'_INJECTED_VARS': json.loads(sys.argv[2])})")
        command = [sys.executable, "-c", runner, str(compiled), json.dumps(injected)]
    completed = subprocess.run(command, env=env, capture_output=True, text=True)
    assert completed.returncode == 0, completed.stdout + completed.stderr
    frame, = [json.loads(line.split(" ", 1)[1]) for line in completed.stdout.splitlines()
              if line.startswith("__ANSIROLL_RESULT__ ")]
    name = injected.get("inventory_hostname", hostname) or socket.gethostname()
    short = Host(name).get_magic_vars()["inventory_hostname_short"]
    assert frame["result"]["msg"] == {
        "name": name, "short": injected.get("inventory_hostname_short", short),
        "groups": injected.get("group_names", ["ungrouped"]),
    }


def test_standalone_rebuilds_each_play_scope_and_retains_host_state(tmp_path):
    from ansiroll import compile_playbook

    (tmp_path / "play-vars.yml").write_text("only_in_first_play: first\n")
    playbook = tmp_path / "play.yml"
    playbook.write_text("""- hosts: all
  gather_facts: true
  vars:
    group_names: [play]
    temporary: first
    changing: before
    ansible_facts:
      alias: "{{ changing }}"
    hostvars:
      other: {scope: play}
  vars_files: [play-vars.yml]
  tasks:
    - assert: {that: "group_names == ['play']"}
    - set_fact:
        my_cached_fact: cached
        cacheable: true
    - set_fact: {changing: after}
    - assert: {that: ansible_facts.alias == 'after'}
    - set_fact: {delegated_fact: delegated}
      delegate_to: localhost
      delegate_facts: true
    - assert: {that: "hostvars.other.scope == 'play'"}
    - debug: {msg: saved}
      register: saved_result
- hosts: all
  gather_facts: false
  tasks:
    - assert:
        that:
          - group_names == ['inventory']
          - temporary is undefined
          - only_in_first_play is undefined
          - saved_result.msg == 'saved'
          - hostvars.localhost.delegated_fact == 'delegated'
          - hostvars.other is undefined
          - my_cached_fact == 'cached'
          - ansible_facts.my_cached_fact == 'cached'
          - ansible_facts.system is defined
          - ansible_facts.alias is undefined
""")
    compiled = tmp_path / "compiled.py"
    compiled.write_text(compile_playbook(str(playbook))[0])
    runner = ("import runpy, sys; runpy.run_path(sys.argv[1], run_name='__main__', "
              "init_globals={'_INJECTED_VARS': {'group_names': ['inventory']}})")
    result = subprocess.run([sys.executable, "-c", runner, str(compiled)], capture_output=True,
                            env=dict(os.environ, ANSIROLL_HOST="worker"), text=True, timeout=45)
    assert result.returncode == 0, result.stdout + result.stderr


def test_standalone_renders_baked_hostname_alias(tmp_path):
    from ansiroll import compile_playbook

    group_vars = tmp_path / "group_vars"
    group_vars.mkdir()
    (group_vars / "all.yml").write_text("inventory_hostname: '{{ configured_name }}'\nconfigured_name: configured\n")
    playbook = tmp_path / "play.yml"
    playbook.write_text("""- hosts: all
  gather_facts: false
  vars:
    configured_name: play-local-name
  tasks:
    - set_fact: {configured_name: written-name}
- hosts: all
  gather_facts: false
  tasks:
    - assert:
        that:
          - inventory_hostname == 'configured'
          - inventory_hostname_short == 'configured'
          - inventory_hostname in hostvars
          - configured_name == 'written-name'
""")
    compiled = tmp_path / "compiled.py"
    compiled.write_text(compile_playbook(str(playbook))[0])
    result = subprocess.run([sys.executable, str(compiled)], env=dict(os.environ, ANSIROLL_HOST="launcher.example"),
                            capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stdout + result.stderr


def test_standalone_baked_hostname_alias_can_use_bundled_filter(tmp_path):
    from ansiroll import compile_playbook

    group_vars = tmp_path / "group_vars"
    group_vars.mkdir()
    (group_vars / "all.yml").write_text("inventory_hostname: \"{{ 'selected' | fixture_hostname }}\"\n")
    plugins = tmp_path / "filter_plugins"
    plugins.mkdir()
    (plugins / "fixture.py").write_text("""
class FilterModule:
    def filters(self):
        return {'fixture_hostname': lambda value: value + '.example'}
""")
    playbook = tmp_path / "play.yml"
    playbook.write_text("""- hosts: all
  gather_facts: false
  tasks:
    - assert: {that: "inventory_hostname == 'selected.example'"}
    - assert: {that: "('task' | fixture_hostname) == 'task.example'"}
""")
    compiled = tmp_path / "compiled.py"
    compiled.write_text(compile_playbook(str(playbook))[0])
    result = subprocess.run([sys.executable, str(compiled)], env=dict(os.environ, ANSIROLL_HOST="launcher.example"),
                            capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stdout + result.stderr


def test_standalone_resolves_inventory_alias_with_configured_datetime_filter(tmp_path, monkeypatch):
    from ansible.plugins.loader import filter_loader
    from ansiroll import compile_playbook
    from ansiroll.loader import _core_version

    if _core_version() < (2, 14):
        pytest.skip("requires legacy-qualified filters")
    group_vars = tmp_path / "group_vars"
    group_vars.mkdir()
    (group_vars / "all.yml").write_text("""inventory_hostname: "{{ selected_host | ansible.legacy.to_datetime }}"
selected_host: "{{ lookup('env', 'ANSIROLL_TEST_DATE_HOST') }}"
""")
    configured = tmp_path / "configured"
    configured.mkdir()
    (configured / "dates.py").write_text("""from pathlib import Path

suffix = Path(__file__).stem

class FilterModule:
    def filters(self):
        return {"to_datetime": lambda value: value + "." + suffix}
""")
    monkeypatch.setattr(filter_loader, "config", [str(configured)])
    monkeypatch.setattr(filter_loader, "_paths", None)
    monkeypatch.setenv("ANSIROLL_TEST_DATE_HOST", "compiled-fixture")
    playbook = tmp_path / "play.yml"
    playbook.write_text("""- hosts: all
  gather_facts: false
  tasks:
    - assert: {that: "inventory_hostname == 'compiled-fixture.dates'"}
    - assert: {that: "inventory_hostname_short == 'compiled-fixture'"}
""")
    compiled = tmp_path / "compiled.py"
    compiled.write_text(compile_playbook(str(playbook))[0])
    env = dict(os.environ, ANSIROLL_HOST="launcher.example", ANSIROLL_TEST_DATE_HOST="runtime-fixture")
    result = subprocess.run([sys.executable, str(compiled)], env=env, capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize("short_override", [None, "preferred"])
def test_standalone_keeps_inventory_alias_consistent_in_vars_files(tmp_path, monkeypatch, short_override):
    from ansiroll import compile_playbook

    group_vars = tmp_path / "group_vars"
    group_vars.mkdir()
    inventory = "inventory_hostname: '{{ selected_host }}'\n"
    inventory += "selected_host: \"{{ lookup('env', 'ANSIROLL_TEST_ALIAS') }}\"\n"
    if short_override:
        inventory += "inventory_hostname_short: preferred\n"
    (group_vars / "all.yml").write_text(inventory)
    short = short_override or "alias"
    (tmp_path / (short + ".yml")).write_text("selected: selected-inventory\n")
    (tmp_path / "fallback.yml").write_text("selected: fallback\n")
    playbook = tmp_path / "play.yml"
    play = """- hosts: all
  gather_facts: false
  vars_files:
    - ["{{ inventory_hostname_short }}.yml", fallback.yml]
  tasks:
    - debug:
        msg: '{{ inventory_hostname }}:{{ inventory_hostname_short }}:{{ selected }}'
"""
    playbook.write_text(play * 2 + """    - debug:
        msg: "{{ lookup('env', 'ANSIROLL_TEST_ALIAS') }}"
""")
    monkeypatch.setenv("ANSIROLL_TEST_ALIAS", "alias.example")
    compiled = tmp_path / "compiled.py"
    compiled.write_text(compile_playbook(str(playbook))[0])
    env = dict(os.environ, ANSIROLL_HOST="launcher.example", ANSIROLL_RAW="1", ANSIROLL_TEST_ALIAS="runtime.example")
    result = subprocess.run([sys.executable, str(compiled)], env=env, capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stdout + result.stderr
    frames = [json.loads(line.split(" ", 1)[1]) for line in result.stdout.splitlines()
              if line.startswith("__ANSIROLL_RESULT__ ")]
    assert [frame["host"] for frame in frames] == ["alias.example"] * 3
    assert [frame["result"]["msg"] for frame in frames] == [
        "alias.example:" + short + ":selected-inventory", "alias.example:" + short + ":selected-inventory",
        "alias.example",
    ]


def test_standalone_uses_resolved_inventory_alias_for_become_and_empty_fallback(monkeypatch):
    from ansiroll.runtime import Runtime, main

    seen = []

    def run_play(runtime, play, **kwargs):
        ctx = runtime.ctx()
        seen.append((runtime.host, ctx["inventory_hostname"], ctx["inventory_hostname_short"],
                     tuple(ctx["hostvars"]), runtime.become_password))

    monkeypatch.setattr(Runtime, "run_play", run_play)
    inventory = {"inventory_hostname": "{{ alias | default('') }}",
                 "ansible_become_pass": "{{ inventory_hostname_short }}"}
    for value in ({"alias": "named.example"}, {}):
        assert main([{}, {}], {}, "", host_vars={**inventory, **value}, launcher_host="launcher.example",
                    pretty=True) == 0
    assert seen == ([('named.example', 'named.example', 'named', ('named.example',), 'named')] * 2
                    + [('launcher.example', 'launcher.example', 'launcher', ('launcher.example',), 'launcher')] * 2)


@pytest.mark.parametrize("core_version", ["2.14", "2.21"])
@pytest.mark.parametrize(("inventory_hostname", "expected_host"), [
    ("literal.example", "literal.example"),
    ("{{ 'alias.example' }}", "alias.example"),
])
def test_standalone_resolves_startup_become_with_play_filter(monkeypatch, core_version, inventory_hostname,
                                                           expected_host):
    from ansiroll import runtime

    monkeypatch.setattr(runtime, "_ANSIROLL_CORE_VERSION", core_version)
    seen = []

    def run_nodes(rt, *args, **kwargs):
        seen.append((rt.host, rt.become_password))

    monkeypatch.setattr(runtime.Runtime, "run_nodes", run_nodes)
    plugin_source = '''
class FilterModule:
    def filters(self):
        return {"to_datetime": lambda value: "fixture-token"}
'''
    host_vars = {
        "inventory_hostname": inventory_hostname,
        "ansible_become_pass": "{{ '2024-02-09 01:02:03' | ansible.legacy.to_datetime }}",
    }
    plays = [{"jinja_plugins": [{"kind": "filter", "name": "fixture", "source": plugin_source}]}]
    assert runtime.main(plays, {}, "", host_vars=host_vars, launcher_host="launcher.example", pretty=True) == 0
    assert seen == [(expected_host, "fixture-token")]


@pytest.mark.parametrize(("persisted", "extra", "expected"), [(False, {}, True), (True, {}, False), (True, {"dry": True}, True)])
def test_standalone_evaluates_play_check_mode_with_play_scope(monkeypatch, persisted, extra, expected):
    from ansiroll.runtime import Runtime, main

    modes = []

    def run_nodes(runtime, tasks, overlay, become):
        modes.append(runtime.check_mode)
        if len(modes) == 1 and persisted:
            runtime._absorb_facts({"action": "set_fact"}, {"ansible_facts": {"dry": False}})

    monkeypatch.setattr(Runtime, "run_nodes", run_nodes)
    plays = [{"vars": {"dry": False}}, {"vars": {"dry": True}, "check_mode": "{{ dry }}"}]
    assert main(plays, {}, "", extra_vars=extra, pretty=True) == 0
    assert modes == [False, expected]


def test_standalone_replays_delegated_facts_over_baked_inventory_alias(tmp_path):
    from ansiroll import compile_playbook

    group_vars = tmp_path / "group_vars"
    group_vars.mkdir()
    (group_vars / "all.yml").write_text("""hostvars:
  other: '{{ stored_inventory }}'
stored_inventory:
  name: original
  ansible_facts: {original: first}
""")
    playbook = tmp_path / "play.yml"
    playbook.write_text("""- hosts: all
  gather_facts: false
  vars:
    hostvars:
      other: {name: play-local}
  tasks:
    - set_fact:
        saved: write
        cacheable: true
      delegate_to: other
      delegate_facts: true
    - assert: {that: "hostvars.other.name == 'play-local' and hostvars.other.saved == 'write'"}
- hosts: all
  gather_facts: false
  tasks:
    - assert:
        that:
          - hostvars.other.name == 'original'
          - hostvars.other.saved == 'write'
          - hostvars.other.ansible_facts.saved == 'write'
          - hostvars.other.ansible_facts.original == 'first'
""")
    compiled = tmp_path / "compiled.py"
    compiled.write_text(compile_playbook(str(playbook))[0])
    result = subprocess.run([sys.executable, str(compiled)], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stdout + result.stderr


def test_standalone_delegated_facts_are_visible_at_next_play_start(monkeypatch):
    from ansiroll.runtime import Runtime, main

    seen = []

    def run_nodes(runtime, tasks, overlay, become):
        seen.append((runtime.check_mode, runtime.become_password))
        if len(seen) == 1:
            runtime._absorb_facts({"action": "set_fact"},
                                  {"ansible_facts": {"dry": True, "token": "test-value"}}, fact_host="localhost")

    monkeypatch.setattr(Runtime, "run_nodes", run_nodes)
    plays = [{}, {"check_mode": "{{ hostvars.localhost.dry }}", "vars": {"hostvars": {"localhost": {"other": 1}}}}]
    assert main(plays, {}, "", host_vars={"inventory_hostname": "worker",
                                        "ansible_become_pass": "{{ hostvars.localhost.token }}"}, pretty=True) == 0
    assert seen == [(False, None), (True, "test-value")]


@pytest.mark.parametrize("explicit", [False, True])
def test_standalone_keeps_delegated_localhost_alias_writes_ordered(monkeypatch, explicit):
    from ansiroll.runtime import Runtime, main

    seen = []

    def run_nodes(runtime, tasks, overlay, become):
        if tasks:
            for name, value in (("localhost", 1), ("127.0.0.1", 2), ("localhost", 3)):
                host = runtime._delegated_fact_host(name)
                runtime._absorb_facts({"action": "set_fact"}, {"ansible_facts": {"saved": value}}, fact_host=host)
        ctx = runtime.ctx()
        seen.append(tuple(runtime.template("{{ hostvars[%r].saved }}" % name, ctx)
                          for name in ("localhost", "127.0.0.1")))

    monkeypatch.setattr(Runtime, "run_nodes", run_nodes)
    host_vars = {"inventory_hostname": "worker"}
    if explicit:
        host_vars["hostvars"] = {"localhost": {}, "127.0.0.1": {}}
    assert main([{"tasks": ["seed"]}, {}], {}, "", host_vars=host_vars, pretty=True) == 0
    expected = (3, 2) if explicit else (3, 3)
    assert seen == [expected, expected]


@pytest.mark.parametrize(("explicit", "keep_scope"), [(False, False), (True, True), (True, False)])
def test_standalone_applies_delegated_localhost_loop_writes_in_order(tmp_path, explicit, keep_scope):
    from ansiroll import compile_playbook

    scope = "  vars:\n    hostvars: {localhost: {}, '127.0.0.1': {}}\n" if explicit else ""
    check_aliases = """    - assert:
        that:
          - hostvars.localhost.saved | int == 3
          - hostvars['127.0.0.1'].saved | int == EXPECTED
""".replace("EXPECTED", "2" if explicit else "3")
    playbook = tmp_path / "play.yml"
    playbook.write_text("""- hosts: all
  gather_facts: false
""" + scope + """  tasks:
    - set_fact:
        saved: "{{ item.value }}"
      delegate_to: "{{ item.host }}"
      delegate_facts: true
      loop:
        - {host: localhost, value: 1}
        - {host: '127.0.0.1', value: 2}
        - {host: localhost, value: 3}
""" + check_aliases + """- hosts: all
  gather_facts: false
""" + (scope if keep_scope else "") + "  tasks:\n" + check_aliases)
    compiled = tmp_path / "compiled.py"
    compiled.write_text(compile_playbook(str(playbook))[0])
    result = subprocess.run([sys.executable, str(compiled)], env=dict(os.environ, ANSIROLL_HOST="worker"),
                            capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stdout + result.stderr


def test_standalone_delegated_facts_keep_local_inventory_binding(tmp_path):
    from ansiroll import compile_playbook

    group_vars = tmp_path / "group_vars"
    group_vars.mkdir()
    (group_vars / "all.yml").write_text("site: inventory\n")
    playbook = tmp_path / "play.yml"
    playbook.write_text("""- hosts: all
  gather_facts: false
  vars:
    site: "{{ selected_site }}"
    selected_site: play
  tasks:
    - assert: {that: "hostvars[inventory_hostname].site == 'inventory'"}
    - set_fact: {saved: write}
      delegate_to: localhost
      delegate_facts: true
    - assert:
        that:
          - hostvars[inventory_hostname].site == 'inventory'
          - hostvars.localhost.saved == 'write'
""")
    compiled = tmp_path / "compiled.py"
    compiled.write_text(compile_playbook(str(playbook))[0])
    result = subprocess.run([sys.executable, str(compiled)], env=dict(os.environ, ANSIROLL_HOST="worker"),
                            capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stdout + result.stderr


def test_standalone_startup_fact_replay_keeps_local_inventory_binding(tmp_path):
    from ansiroll import compile_playbook

    group_vars = tmp_path / "group_vars"
    group_vars.mkdir()
    (group_vars / "all.yml").write_text("site: inventory\n")
    playbook = tmp_path / "play.yml"
    playbook.write_text("""- hosts: all
  gather_facts: false
  tasks:
    - set_fact: {saved: selected}
      delegate_to: localhost
      delegate_facts: true
- hosts: all
  gather_facts: false
  vars:
    site: "{{ selected_site }}"
    selected_site: play
  tasks:
    - assert: {that: "hostvars[inventory_hostname].site == 'inventory'"}
""")
    compiled = tmp_path / "compiled.py"
    compiled.write_text(compile_playbook(str(playbook))[0])
    result = subprocess.run([sys.executable, str(compiled)], env=dict(os.environ, ANSIROLL_HOST="worker"),
                            capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stdout + result.stderr


def test_standalone_delegated_fact_replay_keeps_other_hosts_task_scoped(tmp_path):
    from ansiroll import compile_playbook

    group_vars = tmp_path / "group_vars"
    group_vars.mkdir()
    (group_vars / "all.yml").write_text("""hostvars:
  other: "{{ entry }}"
entry: {site: inventory}
""")
    playbook = tmp_path / "play.yml"
    playbook.write_text("""- hosts: all
  gather_facts: false
  tasks:
    - assert: {that: "hostvars.other.site == 'task'"}
      vars: {entry: {site: task}}
    - set_fact: {saved: selected}
      delegate_to: localhost
      delegate_facts: true
    - assert: {that: "hostvars.other.site == 'task'"}
      vars: {entry: {site: task}}
""")
    compiled = tmp_path / "compiled.py"
    compiled.write_text(compile_playbook(str(playbook))[0])
    result = subprocess.run([sys.executable, str(compiled)], env=dict(os.environ, ANSIROLL_HOST="worker"),
                            capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stdout + result.stderr


def test_standalone_delegated_facts_select_vars_files_in_later_play(tmp_path):
    from ansiroll import compile_playbook

    (tmp_path / "selected.vars.yml").write_text("selection: matched\n")
    playbook = tmp_path / "play.yml"
    playbook.write_text("""- hosts: all
  gather_facts: false
  tasks:
    - set_fact: {saved: selected}
      delegate_to: localhost
      delegate_facts: true
- hosts: all
  gather_facts: false
  vars_files:
    - '{{ hostvars.localhost.saved }}.vars.yml'
  tasks:
    - assert: {that: "selection == 'matched'"}
""")
    compiled = tmp_path / "compiled.py"
    compiled.write_text(compile_playbook(str(playbook))[0])
    result = subprocess.run([sys.executable, str(compiled)], env=dict(os.environ, ANSIROLL_HOST="worker"),
                            capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stdout + result.stderr


def test_standalone_fact_replay_preserves_host_binding_for_handler_name(tmp_path):
    from ansiroll import compile_playbook

    group_vars = tmp_path / "group_vars"
    group_vars.mkdir()
    (group_vars / "all.yml").write_text("""hostvars:
  other: "{{ entry }}"
entry: {site: inventory}
""")
    playbook = tmp_path / "play.yml"
    playbook.write_text("""- hosts: all
  gather_facts: false
  tasks:
    - set_fact: {saved: fixture}
      delegate_to: localhost
      delegate_facts: true
    - debug: {msg: notify}
      changed_when: true
      notify: run task
  handlers:
    - name: 'run {{ hostvars.other.site }}'
      vars: {entry: {site: task}}
      debug: {msg: handler reached}
""")
    compiled = tmp_path / "compiled.py"
    compiled.write_text(compile_playbook(str(playbook))[0])
    result = subprocess.run([sys.executable, str(compiled)], env=dict(os.environ, ANSIROLL_HOST="worker"),
                            capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "handler reached" in result.stdout


def test_standalone_fact_replay_resolves_local_members_in_completed_scope(tmp_path):
    from ansiroll import compile_playbook

    group_vars = tmp_path / "group_vars"
    group_vars.mkdir()
    (group_vars / "all.yml").write_text("""hostvars:
  worker:
    site: "{{ vars.entry }}"
    unread: "{{ hostvars }}"
""")
    playbook = tmp_path / "play.yml"
    playbook.write_text("""- hosts: all
  gather_facts: false
  tasks:
    - set_fact: {saved: fixture}
      delegate_to: localhost
      delegate_facts: true
    - debug: {msg: "{{ hostvars.worker.site }}"}
      vars: {entry: task}
      changed_when: true
      notify: run handler
  handlers:
    - name: 'run {{ hostvars.worker.site }}'
      vars: {entry: handler}
      debug: {msg: handler reached}
""")
    compiled = tmp_path / "compiled.py"
    compiled.write_text(compile_playbook(str(playbook))[0])
    result = subprocess.run([sys.executable, str(compiled)], env=dict(os.environ, ANSIROLL_HOST="worker"),
                            capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stdout + result.stderr
    assert '"msg": "task"' in result.stdout
    assert "handler reached" in result.stdout


@pytest.mark.parametrize("namespace", ["{{ existing_facts }}", "{{ {'copied': hostvars} }}", "before {{ 1 / 0 }}"])
def test_standalone_raw_state_keeps_unread_host_templates(tmp_path, namespace):
    from ansiroll import compile_playbook
    from ansiroll.runtime import STATE_MARKER, STATS_MARKER

    group_vars = tmp_path / "group_vars"
    group_vars.mkdir()
    (group_vars / "all.yml").write_text("""hostvars:
  other: "{{ hostvars }}"
  localhost:
    ansible_facts: "NAMESPACE"
existing_facts:
  copied: ordinary
  pending: "{{ missing }}"
""".replace("NAMESPACE", namespace))
    playbook = tmp_path / "play.yml"
    playbook.write_text("""- hosts: all
  gather_facts: false
  tasks:
    - set_fact:
        saved: fixture
        cacheable: true
      delegate_to: localhost
      delegate_facts: true
""")
    compiled = tmp_path / "compiled.py"
    compiled.write_text(compile_playbook(str(playbook))[0])
    result = subprocess.run([sys.executable, str(compiled)],
                            env=dict(os.environ, ANSIROLL_HOST="worker", ANSIROLL_RAW="1"),
                            capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stdout + result.stderr
    frames = dict(line.split(" ", 1) for line in result.stdout.splitlines() if line.startswith("__ANSIROLL_"))
    state = json.loads(frames[STATE_MARKER])
    hostvars = state["vars"]["hostvars"]
    assert hostvars["other"] == "{{ hostvars }}"
    assert hostvars["localhost"]["saved"] == "fixture"
    facts = hostvars["localhost"]["ansible_facts"]
    assert facts["saved"] == "fixture"
    if namespace == "{{ existing_facts }}":
        assert facts == {"saved": "fixture", "copied": "ordinary", "pending": "{{ missing }}"}
    elif namespace == "{{ {'copied': hostvars} }}":
        assert facts["copied"]["other"] == "{{ hostvars }}"
    else:
        assert facts == {"saved": "fixture"}
    assert json.loads(frames[STATS_MARKER])["stats"]["ok"] == 1


def test_standalone_merges_delegated_cached_facts_into_templated_namespace(tmp_path):
    from ansiroll import compile_playbook

    playbook = tmp_path / "play.yml"
    playbook.write_text("""- hosts: all
  gather_facts: false
  vars:
    existing_facts:
      existing: "{{ changing }}"
      pending: "{{ undefined_sibling }}"
    changing: before
    hostvars:
      recipient:
        ansible_facts: "{{ existing_facts }}"
  tasks:
    - set_fact:
        saved: new
        cacheable: true
      delegate_to: recipient
      delegate_facts: true
    - assert:
        that:
          - hostvars.recipient.ansible_facts.saved == 'new'
          - hostvars.recipient.ansible_facts.existing == 'before'
    - set_fact: {changing: after}
    - assert:
        that:
          - hostvars.recipient.ansible_facts.saved == 'new'
          - hostvars.recipient.ansible_facts.existing == 'after'
""")
    compiled = tmp_path / "compiled.py"
    compiled.write_text(compile_playbook(str(playbook))[0])
    result = subprocess.run([sys.executable, str(compiled)], env=dict(os.environ, ANSIROLL_HOST="worker"),
                            capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stdout + result.stderr


def test_standalone_implicit_setup_replays_delegated_facts(monkeypatch):
    from ansiroll.runtime import Runtime, main

    setup = []

    def run_nodes(runtime, tasks, overlay, become):
        if tasks:
            runtime._absorb_facts({"action": "set_fact"},
                                  {"ansible_facts": {"setup_ready": True, "setup_value": "persisted"}},
                                  fact_host="localhost")

    def run_module(runtime, name, args, **kwargs):
        assert name == "ansible.builtin.setup"
        setup.append((args.get("fact_path"), runtime._module_env))
        return {"ansible_facts": {}}

    monkeypatch.setattr(Runtime, "run_nodes", run_nodes)
    monkeypatch.setattr(Runtime, "run_module", run_module)
    monkeypatch.setenv("ANSIROLL_FAST_FACTS", "0")
    plays = [{"tasks": ["seed"]}, {
        "gather_facts": True,
        "gather_when": ["hostvars.localhost.setup_ready | default(false)"],
        "environment": [{"ANSIROLL_SETUP_PROBE": "{{ hostvars.localhost.setup_value }}"}],
        "gather_setup_options": {"fact_path": "{{ hostvars.localhost.setup_value }}"},
        "gather_setup_scope": {"defaults": {}, "role_exports": [], "magic": {}},
    }]
    assert main(plays, {}, "", host_vars={"inventory_hostname": "worker"}, pretty=True) == 0
    assert setup == [("persisted", {"ANSIROLL_SETUP_PROBE": "persisted"})]


@pytest.mark.parametrize(("hostvars", "condition", "failures"), [
    ("before {{ 1 / 0 }}", None, 0),
    ("before {{ 1 / 0 }}", "hostvars.localhost.saved == 'fixture'", 1),
    ("{{ authored_hosts }}", "hostvars.localhost.saved == 'fixture' and "
     "hostvars.localhost.authored == 'kept' and hostvars.worker.authored == 'local'", 0),
])
def test_standalone_replays_delegated_facts_with_top_level_hostvars_template(tmp_path, hostvars, condition, failures):
    from ansiroll import compile_playbook
    from ansiroll.runtime import STATE_MARKER, STATS_MARKER

    playbook = tmp_path / "play.yml"
    check = '    - assert: {that: "%s"}\n' % condition if condition else ""
    playbook.write_text("""- hosts: all
  gather_facts: false
  tasks:
    - set_fact: {saved: fixture}
      delegate_to: localhost
      delegate_facts: true
- hosts: all
  gather_facts: false
  vars:
    hostvars: "HOSTVARS"
    authored_hosts:
      localhost: {saved: replaced, authored: kept}
      worker: {authored: local}
  tasks:
    - debug: {msg: reached}
""".replace("HOSTVARS", hostvars) + check)
    compiled = tmp_path / "compiled.py"
    compiled.write_text(compile_playbook(str(playbook))[0])
    result = subprocess.run([sys.executable, str(compiled)],
                            env=dict(os.environ, ANSIROLL_HOST="worker", ANSIROLL_RAW="1"),
                            capture_output=True, text=True, timeout=30)
    assert result.returncode == failures, result.stdout + result.stderr
    frames = dict(line.split(" ", 1) for line in result.stdout.splitlines() if line.startswith("__ANSIROLL_"))
    assert json.loads(frames[STATE_MARKER])["vars"]["hostvars"]["localhost"]["saved"] == "fixture"
    stats = json.loads(frames[STATS_MARKER])["stats"]
    assert stats["ok"] == (3 if check and not failures else 2)
    assert stats["failures"] == failures


@pytest.mark.parametrize("hostvars", ['"{{ authored_hosts }}"', '{127.0.0.1: {authored: explicit}}'])
def test_standalone_delegated_facts_keep_authored_loopback_hosts_distinct(tmp_path, hostvars):
    from ansiroll import compile_playbook
    from ansiroll.runtime import STATE_MARKER

    playbook = tmp_path / "play.yml"
    playbook.write_text("""- hosts: all
  gather_facts: false
  tasks:
    - set_fact: {saved: original}
      delegate_to: localhost
      delegate_facts: true
- hosts: all
  gather_facts: false
  vars:
    hostvars: HOSTVARS
    authored_hosts:
      127.0.0.1: {authored: explicit}
  tasks:
    - set_fact: {saved: target}
      delegate_to: 127.0.0.1
      delegate_facts: true
    - assert:
        that:
          - hostvars.localhost.saved == 'original'
          - hostvars['127.0.0.1'].saved == 'target'
          - hostvars['127.0.0.1'].authored == 'explicit'
""".replace("HOSTVARS", hostvars))
    script = tmp_path / "compiled.py"
    script.write_text(compile_playbook(str(playbook))[0])
    result = subprocess.run([sys.executable, str(script)],
                            env=dict(os.environ, ANSIROLL_HOST="worker", ANSIROLL_RAW="1"),
                            capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stdout + result.stderr
    state, = [json.loads(line.split(" ", 1)[1]) for line in result.stdout.splitlines()
              if line.startswith(STATE_MARKER + " ")]
    assert state["vars"]["hostvars"]["localhost"]["saved"] == "original"
    assert state["vars"]["hostvars"]["127.0.0.1"]["saved"] == "target"


@pytest.mark.parametrize("hostvars", ['"{{ authored_hosts }}"', '{localhost: {kept: authored}}'])
@pytest.mark.parametrize("looped", [False, True], ids=["single", "loop"])
def test_standalone_first_delegated_loopback_uses_the_authored_host(tmp_path, hostvars, looped):
    from ansiroll import compile_playbook

    loop = "      loop: [first]\n" if looped else ""
    playbook = tmp_path / "play.yml"
    playbook.write_text("""- hosts: all
  gather_facts: false
  vars:
    hostvars: HOSTVARS
    authored_hosts:
      localhost: {kept: authored}
      unrelated: "{{ undefined_fixture }}"
  tasks:
    - set_fact: {saved: fixture}
      delegate_to: 127.0.0.1
      delegate_facts: true
LOOP    - assert:
        that:
          - hostvars.localhost.saved == 'fixture'
          - hostvars.localhost.kept == 'authored'
          - hostvars['127.0.0.1'].kept == 'authored'
""".replace("HOSTVARS", hostvars).replace("LOOP", loop))
    script = tmp_path / "compiled.py"
    script.write_text(compile_playbook(str(playbook))[0])
    result = subprocess.run([sys.executable, str(script)], env=dict(os.environ, ANSIROLL_HOST="fixture-runner"),
                            capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stdout + result.stderr



@pytest.mark.parametrize("looped", [False, True], ids=["single", "loop"])
def test_standalone_first_self_delegated_fact_does_not_resolve_hostvars(tmp_path, looped):
    from ansiroll import compile_playbook

    loop = "      loop: [first]\n" if looped else ""
    playbook = tmp_path / "play.yml"
    playbook.write_text("""- hosts: all
  gather_facts: false
  vars:
    hostvars: "before {{ 1 / 0 }}"
  tasks:
    - set_fact: {saved: fixture}
      delegate_to: localhost
      delegate_facts: true
LOOP    - assert:
        that: saved == 'fixture'
""".replace("LOOP", loop))
    script = tmp_path / "compiled.py"
    script.write_text(compile_playbook(str(playbook))[0])
    result = subprocess.run([sys.executable, str(script)], env=dict(os.environ, ANSIROLL_HOST="localhost"),
                            capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stdout + result.stderr


def test_standalone_first_loop_fact_keeps_validated_separate_loopback_host(tmp_path):
    from ansiroll import compile_playbook

    playbook = tmp_path / "play.yml"
    playbook.write_text("""- hosts: all
  gather_facts: false
  vars:
    hostvars: "{{ authored_hosts }}"
    authored_hosts:
      localhost: {kept: local}
      127.0.0.1: {kept: remote}
  tasks:
    - set_fact: {saved: fixture}
      delegate_to: 127.0.0.1
      delegate_facts: true
      loop: [first]
    - assert:
        that:
          - saved is undefined
          - hostvars.localhost.kept == 'local'
          - hostvars.localhost.saved is undefined
          - hostvars['127.0.0.1'].kept == 'remote'
          - hostvars['127.0.0.1'].saved == 'fixture'
""")
    script = tmp_path / "compiled.py"
    script.write_text(compile_playbook(str(playbook))[0])
    result = subprocess.run([sys.executable, str(script)], env=dict(os.environ, ANSIROLL_HOST="localhost"),
                            capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stdout + result.stderr


def test_standalone_mixed_delegated_loop_preserves_explicit_cached_namespace(tmp_path):
    from ansiroll import compile_playbook

    playbook = tmp_path / "play.yml"
    check = """    - assert:
        that:
          - ansible_facts.initial == 'kept'
          - ansible_facts.fixture_value == 'fixture-local'
          - hostvars.localhost.ansible_facts.fixture_value == 'localhost'
"""
    playbook.write_text("""- hosts: all
  gather_facts: false
  tasks:
    - set_fact: {ansible_facts: {initial: kept}}
    - set_fact:
        fixture_value: "{{ item }}"
        cacheable: true
      delegate_to: "{{ item }}"
      delegate_facts: "{{ item != 'fixture-local' }}"
      loop: [fixture-local, localhost]
""" + check + """- hosts: all
  gather_facts: false
  tasks:
""" + check)
    script = tmp_path / "compiled.py"
    script.write_text(compile_playbook(str(playbook))[0])
    result = subprocess.run([sys.executable, str(script)], env=dict(os.environ, ANSIROLL_HOST="fixture-runner"),
                            capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize("looped", [False, True], ids=["single", "loop"])
@pytest.mark.parametrize("broken", [False, True], ids=["mapping", "error"])
def test_standalone_resolves_templated_hosts_before_first_delegated_write(tmp_path, looped, broken):
    from ansiroll import compile_playbook
    from ansiroll.runtime import STATE_MARKER, STATS_MARKER

    target = '"{{ item }}"' if looped else "fixture-target"
    hostvars = "before {{ 1 / 0 }}" if broken else "{{ authored_hosts }}"
    loop = "      loop: [fixture-target, absent-target]\n" if looped else ""
    playbook = tmp_path / "play.yml"
    playbook.write_text(f"""- hosts: all
  gather_facts: false
  vars:
    hostvars: "{hostvars}"
    authored_hosts:
      fixture-target: {{saved: prior, kept: authored}}
      unrelated-host:
        unused: "{{{{ undefined_fixture_member }}}}"
  tasks:
    - debug: {{msg: reached before delegation}}
    - set_fact: {{saved: written}}
      delegate_to: {target}
      delegate_facts: true
      ignore_errors: true
{loop}    - debug: {{msg: reached after delegation}}
""")
    script = tmp_path / "compiled.py"
    script.write_text(compile_playbook(str(playbook))[0])
    result = subprocess.run([sys.executable, str(script)],
                            env=dict(os.environ, ANSIROLL_HOST="fixture-runner", ANSIROLL_RAW="1"),
                            capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "reached before delegation" in result.stdout
    assert "reached after delegation" in result.stdout
    frames = dict(line.split(" ", 1) for line in result.stdout.splitlines() if line.startswith("__ANSIROLL_"))
    stats = json.loads(frames[STATS_MARKER])["stats"]
    assert stats["ignored"] == int(broken)
    if not broken:
        state = json.loads(frames[STATE_MARKER])["vars"]
        assert state["hostvars"]["fixture-target"] == {"saved": "written", "kept": "authored"}
        assert "absent-target" not in state["hostvars"]
        assert "saved" not in state


@pytest.mark.parametrize("include_local", [False, True], ids=["delegated-only", "mixed"])
def test_standalone_keeps_delegated_loop_facts_private_if_alias_validation_fails(tmp_path, include_local):
    from ansiroll import compile_playbook
    from ansiroll.runtime import STATE_MARKER, STATS_MARKER

    playbook = tmp_path / "play.yml"
    playbook.write_text("""- hosts: all
  gather_facts: false
  vars:
    hostvars: "before {{ 1 / 0 }}"
  tasks:
    - set_fact:
        fixture_value: "{{ item }}"
        cacheable: true
      delegate_to: "{{ item }}"
      delegate_facts: "{{ item != 'fixture-local' }}"
      loop: [LOCAL_ITEMlocalhost, '127.0.0.1']
      ignore_errors: true
      register: attempt
    - debug: {msg: reached after the loop}
""".replace("LOCAL_ITEM", "fixture-local, " if include_local else ""))
    script = tmp_path / "compiled.py"
    script.write_text(compile_playbook(str(playbook))[0])
    result = subprocess.run([sys.executable, str(script)],
                            env=dict(os.environ, ANSIROLL_HOST="fixture-runner", ANSIROLL_RAW="1"),
                            capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "reached after the loop" in result.stdout
    frames = dict(line.split(" ", 1) for line in result.stdout.splitlines() if line.startswith("__ANSIROLL_"))
    stats = json.loads(frames[STATS_MARKER])["stats"]
    state = json.loads(frames[STATE_MARKER])["vars"]
    assert stats["ignored"] == 1
    attempt = state["attempt"]
    assert attempt["failed"]
    assert any("division by zero" in item.get("msg", "") for item in [attempt, *attempt.get("results", [])])
    assert state["hostvars"] == "before {{ 1 / 0 }}"
    if include_local:
        assert state["fixture_value"] == "fixture-local"
        assert state["ansible_facts"]["fixture_value"] == "fixture-local"
    else:
        assert "fixture_value" not in state


def test_standalone_loop_commit_discards_writes_if_staged_alias_resolution_fails(monkeypatch):
    from ansiroll.runtime import Runtime

    runtime = Runtime({}, "", {"inventory_hostname": "fixture-runner"}, standalone_delegated_facts={})
    task = {"action": "set_fact"}
    resolve = runtime._delegated_fact_host

    def fail_after_first_write(target):
        if target == "127.0.0.1" and runtime._standalone_delegated_facts:
            raise ValueError("synthetic staged alias failure")
        return resolve(target)

    monkeypatch.setattr(runtime, "_delegated_fact_host", fail_after_first_write)
    pending = [
        (None, {"ansible_facts": {"local_fixture": True}}, False, None),
        ("localhost", {"ansible_facts": {"remote_fixture": 1}}, False, None),
        ("127.0.0.1", {"ansible_facts": {"remote_fixture": 2}}, False, None),
    ]
    with pytest.raises(ValueError, match="synthetic staged alias failure"):
        runtime._commit_loop_facts(task, pending, True, None)
    assert runtime._standalone_delegated_facts == {}
    assert "hostvars" not in runtime.vars
    assert runtime.vars["local_fixture"] is True


def test_standalone_raw_state_replays_saved_delegated_facts_when_setup_fails(monkeypatch, capsys):
    from ansiroll.runtime import Runtime, STATE_MARKER, STATS_MARKER, main

    def run_nodes(runtime, tasks, overlay, become):
        assert tasks == ["seed"]
        runtime._absorb_facts({"action": "set_fact"}, {
            "ansible_facts": {"saved": "fixture"}, "_ansible_facts_cacheable": True,
        }, fact_host="localhost")

    def run_module(runtime, name, args, **kwargs):
        assert name == "ansible.builtin.setup"
        return {"failed": True, "msg": "synthetic setup failure"}

    monkeypatch.setattr(Runtime, "run_nodes", run_nodes)
    monkeypatch.setattr(Runtime, "run_module", run_module)
    monkeypatch.setenv("ANSIROLL_FAST_FACTS", "0")
    assert main([{"tasks": ["seed"]}, {"gather_facts": True}], {}, "", launcher_host="worker", pretty=False) == 1
    frames = dict(line.split(" ", 1) for line in capsys.readouterr().out.splitlines()
                  if line.startswith("__ANSIROLL_"))
    hostvars = json.loads(frames[STATE_MARKER])["vars"]["hostvars"]
    assert hostvars["localhost"] == {"saved": "fixture", "ansible_facts": {"saved": "fixture"}}
    assert json.loads(frames[STATS_MARKER])["stats"]["failures"] == 1


def test_standalone_implicit_setup_preserves_written_fact_namespace(monkeypatch):
    from ansiroll.runtime import Runtime, main

    setup = []
    observed = []

    def run_nodes(runtime, tasks, overlay, become):
        if tasks == ["seed"]:
            runtime._absorb_facts({"action": "set_fact"}, {"ansible_facts": {"ansible_facts": {"manual": True}}})
        elif tasks == ["observe"]:
            observed.append(dict(runtime.vars["ansible_facts"]))

    def run_module(runtime, name, args, **kwargs):
        assert name == "ansible.builtin.setup"
        setup.append(name)
        return {"ansible_facts": {"ansible_system": "fixture"}}

    monkeypatch.setattr(Runtime, "run_nodes", run_nodes)
    monkeypatch.setattr(Runtime, "run_module", run_module)
    monkeypatch.setenv("ANSIROLL_FAST_FACTS", "0")
    gather = {"gather_facts": True, "smart_gathering": True, "tasks": ["observe"]}
    assert main([{"tasks": ["seed"]}, gather, gather], {}, "", pretty=True) == 0
    assert observed == [{"manual": True, "system": "fixture", "_ansible_facts_gathered": True}] * 2
    assert len(setup) == 1


@pytest.mark.parametrize("host_entry", ["{alias: '{{ changing }}'}", "'{{ inventory_entry }}'"])
def test_standalone_delegated_facts_keep_other_hostvars_members_lazy(tmp_path, host_entry):
    from ansiroll import compile_playbook

    playbook = tmp_path / "play.yml"
    playbook.write_text("""- hosts: all
  gather_facts: false
  tasks:
    - set_fact: {saved: persisted}
      delegate_to: localhost
      delegate_facts: true
- hosts: all
  gather_facts: false
  vars:
    changing: first
    inventory_entry: {alias: first}
    hostvars:
      localhost: HOST_ENTRY
  tasks:
    - assert: {that: "hostvars.localhost.saved == 'persisted' and hostvars.localhost.alias == 'first'"}
    - set_fact:
        changing: second
        inventory_entry: {alias: second}
    - assert: {that: "hostvars.localhost.saved == 'persisted' and hostvars.localhost.alias == 'second'"}
""".replace("HOST_ENTRY", host_entry))
    compiled = tmp_path / "compiled.py"
    compiled.write_text(compile_playbook(str(playbook))[0])
    result = subprocess.run([sys.executable, str(compiled)], env=dict(os.environ, ANSIROLL_HOST="worker"),
                            capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stdout + result.stderr


def test_standalone_uses_previous_host_fact_to_resolve_become_password(monkeypatch):
    from ansiroll.runtime import Runtime, main

    passwords = []
    facts = []

    def run_play(runtime, play, **kwargs):
        passwords.append(runtime.become_password)
        facts.append(runtime.vars.get("ansible_facts"))
        if play.get("set_password"):
            runtime._absorb_facts({"action": "set_fact"}, {"ansible_facts": {"ansible_become_pass": "synthetic"}})

    monkeypatch.setattr(Runtime, "run_play", run_play)
    assert main([{"set_password": True}, {}], {}, "", pretty=True) == 0
    assert passwords == [None, "synthetic"]
    assert facts == [None, {}]


@pytest.mark.parametrize(("host", "selector", "short_override"), [
    ("node.example.test", "inventory_hostname_short | default(profile)", None),
    ("node.example.test", "inventory_hostname_short | default(profile)", "override"),
    ("", "inventory_hostname | default(profile, true)", None),
])
def test_standalone_vars_file_uses_only_explicit_inventory_inputs(tmp_path, host, selector, short_override):
    import socket

    from ansible.inventory.host import Host
    from ansiroll import compile_playbook

    play = """- hosts: all
  gather_facts: false
  vars_files:
    - "profiles/{{ %s }}.yml"
  tasks:
    - debug:
        msg: '{{ inventory_hostname }}:{{ inventory_hostname_short }}:{{ selected }}'
""" % selector
    playbook = tmp_path / "play.yml"
    playbook.write_text(play * 2)
    profiles = tmp_path / "profiles"
    profiles.mkdir()
    (profiles / "deployment.yml").write_text("selected: deployment\n")
    (profiles / "override.yml").write_text("selected: override\n")
    compiled = tmp_path / "compiled.py"
    compiled.write_text(compile_playbook(str(playbook))[0])
    inputs = {"profile": "deployment"}
    if short_override:
        inputs["inventory_hostname_short"] = short_override
    env = dict(os.environ, ANSIROLL_HOST=host, ANSIROLL_RAW="1", ANSIROLL_EXTRA_VARS=json.dumps(inputs))
    env.pop("ANSIROLL_VARS_FILE", None)
    completed = subprocess.run([sys.executable, str(compiled)], env=env, capture_output=True, text=True)
    assert completed.returncode == 0, completed.stdout + completed.stderr
    messages = [json.loads(line.split(" ", 1)[1])["result"]["msg"] for line in completed.stdout.splitlines()
                if line.startswith("__ANSIROLL_RESULT__ ")]
    name = host or socket.gethostname()
    short = short_override or Host(name).get_magic_vars()["inventory_hostname_short"]
    assert messages == [f"{name}:{short}:{short_override or 'deployment'}"] * 2


def test_freezing_keeps_inventory_dependent_play_vars_dynamic(tmp_path):
    from ansiroll import compile_playbook

    playbook = tmp_path / "play.yml"
    playbook.write_text("""- hosts: all
  gather_facts: false
  vars:
    selected_name: "{{ inventory_hostname_short | default('fallback') }}"
  tasks:
    - debug: {msg: '{{ selected_name }}'}
""")
    compiled = tmp_path / "compiled.py"
    compiled.write_text(compile_playbook(str(playbook), freeze_playbook_vars=True)[0])
    env = dict(os.environ, ANSIROLL_HOST="node.example.test", ANSIROLL_RAW="1")
    completed = subprocess.run([sys.executable, str(compiled)], env=env, capture_output=True, text=True, check=True)
    frame, = [json.loads(line.split(" ", 1)[1]) for line in completed.stdout.splitlines()
              if line.startswith("__ANSIROLL_RESULT__ ")]
    assert frame["result"]["msg"] == "node"


def test_inventory_defaults_apply_when_preparing_role_handler_variables():
    from ansiroll.runtime import _INCLUDE_PARAMS_KEY, Runtime

    runtime = Runtime({}, "", {"inventory_hostname": "node.example.test"},
                      inventory_defaults={"inventory_hostname_short": "node"})
    handler = {"args": {"msg": "{{ short }}"}}
    scope = runtime._handler_scope(
        handler, {_INCLUDE_PARAMS_KEY: {"short": "{{ inventory_hostname_short | default('missing') }}"}})
    assert runtime.template(handler["args"]["msg"], runtime._task_ctx(handler, scope)) == "node"


def test_explicit_empty_play_hostname_takes_precedence_over_inventory_default():
    from ansiroll.runtime import Runtime

    runtime = Runtime({}, "", {"inventory_hostname": ""}, inventory_defaults={"inventory_hostname": "node"})
    assert runtime.ctx()["inventory_hostname"] == "node"
    runtime.run_play({"vars": {"inventory_hostname": ""}})
    assert runtime._task_ctx({}, {})["inventory_hostname"] == ""


@pytest.mark.parametrize(("variables", "expression"), [
    ("", "'no' if group_names is defined else true"),
    ("  vars:\n    checksum_flag: \"{{ 'no' if group_names is defined else true }}\"\n",
     "checksum_flag | default(true)"),
])
def test_tree_shaking_keeps_official_stat_for_inventory_dependent_args(tmp_path, variables, expression):
    from ansiroll import compile_playbook

    source = tmp_path / "data"
    source.write_text("checksum input\n")
    playbook = tmp_path / "play.yml"
    playbook.write_text("""- hosts: all
  gather_facts: false
%s  tasks:
    - ansible.builtin.stat:
        path: %s
        get_checksum: "{{ %s }}"
""" % (variables, json.dumps(str(source)), expression))
    compiled = tmp_path / "compiled.py"
    contents, manifest = compile_playbook(str(playbook), tree_shake=True, freeze_playbook_vars=True)
    assert "ansible.builtin.stat" in manifest["modules"]
    assert "ansible.builtin.stat" not in manifest["accelerated_only_modules"]
    compiled.write_text(contents)
    env = dict(os.environ, ANSIROLL_RAW="1", ANSIROLL_ACCELERATED_MODULES="stat")
    completed = subprocess.run([sys.executable, str(compiled)], env=env, capture_output=True, text=True, check=True)
    frame, = [json.loads(line.split(" ", 1)[1]) for line in completed.stdout.splitlines()
              if line.startswith("__ANSIROLL_RESULT__ ")]
    assert frame["result"]["stat"]["exists"]
    assert "checksum" not in frame["result"]["stat"]


@pytest.mark.parametrize("expression", ["group_names is defined", "play_flag | default(false)"])
def test_tree_shaking_keeps_inventory_dependent_extra_var_condition(tmp_path, expression):
    from ansiroll import compile_playbook

    playbook = tmp_path / "play.yml"
    playbook.write_text("""- hosts: all
  gather_facts: false
  vars:
    play_flag: '{{ group_names is defined }}'
  tasks:
    - debug: {msg: inventory is available}
      when: run_task
""")
    contents, _ = compile_playbook(str(playbook), tree_shake=True,
                                   extra_vars={"run_task": "{{ " + expression + " }}"})
    compiled = tmp_path / "compiled.py"
    compiled.write_text(contents)
    env = dict(os.environ, ANSIROLL_RAW="1")
    completed = subprocess.run([sys.executable, str(compiled)], env=env, capture_output=True, text=True, check=True)
    frame, = [json.loads(line.split(" ", 1)[1]) for line in completed.stdout.splitlines()
              if line.startswith("__ANSIROLL_RESULT__ ")]
    assert frame["result"]["msg"] == "inventory is available"


def test_bundle_union_deduplicates_identical_import_paths():
    shared = {"ansible/module_utils/shared.py": b"VALUE = 1\n"}
    modules = {
        "one": {"module_fqn": "ansible.modules.one", "profile": "legacy",
                "zip": _module_zip(dict(shared, **{"ansible/modules/one.py": b"pass\n"}))},
        "alias": {"module_fqn": "ansible.modules.one", "profile": "legacy",
                  "zip": _module_zip(dict(shared, **{"ansible/modules/one.py": b"pass\n"}))},
    }

    import_bundle, data_bundle, stats = _build_bundles([], modules)
    with zipfile.ZipFile(io.BytesIO(import_bundle)) as archive:
        assert archive.namelist().count("ansible/module_utils/shared.py") == 1
        assert archive.namelist().count("ansible/modules/one.py") == 1
    assert stats["unique_module_archives"] == 1
    assert stats["import_encoded_size"] == len(base64.b64encode(import_bundle))
    assert stats["data_encoded_size"] == len(base64.b64encode(data_bundle))


def test_frozen_encoding_preserves_tuple_and_literal_string_types():
    from ansiroll.runtime import (
        _UnsafeText, _UntrustedConditionValue, _decode_frozen_value,
    )

    value = {"mapping": ("{{ label }}", _UntrustedConditionValue("literal"))}
    decoded = _decode_frozen_value(json.loads(json.dumps(_encode_rendered(value))))

    assert decoded == value
    assert isinstance(decoded["mapping"][0], _UnsafeText)
    assert isinstance(decoded["mapping"][1], _UntrustedConditionValue)


def test_resolved_play_vars_preserve_ansible_role_magic_lists():
    play = SimpleNamespace(vars={"ordinary": "play"}, vars_files=[], _loader=None)
    role_magic = {
        "role_names": ["app"],
        "ansible_play_role_names": ["app"],
        "ansible_role_names": ["app", "dependency"],
        "ansible_dependent_role_names": ["dependency"],
    }

    resolved = _resolved_play_vars(
        play, {"ordinary": "resolved", **role_magic}, "/unused"
    )

    assert resolved == {"ordinary": "resolved", **role_magic}


def test_bundle_union_rejects_conflicting_import_paths():
    modules = {
        "one": {"module_fqn": "x.one", "zip": _module_zip({"x/shared.py": b"one"})},
        "two": {"module_fqn": "x.two", "zip": _module_zip({"x/shared.py": b"two"})},
    }

    with pytest.raises(RuntimeError, match="conflicting import bundle entry.*x/shared.py"):
        _build_bundles([], modules)


def test_deterministic_zip_has_stable_bytes_and_metadata():
    entries = {"b": b"two", "a": b"one"}
    first = _deterministic_zip(entries)
    second = _deterministic_zip(entries)

    assert first == second
    with zipfile.ZipFile(io.BytesIO(first)) as archive:
        assert archive.namelist() == ["a", "b"]
        assert all(info.date_time == (1980, 1, 1, 0, 0, 0)
                   for info in archive.infolist())


def test_generated_agent_bundles_template_runtimes_for_stdlib_only_target(tmp_path):
    agent = tmp_path / "agent.py"
    agent.write_text(_render_source([], {}, ""))
    env = dict(os.environ)
    env["PYTHONPATH"] = ""
    probe = (
        "import runpy, sys, tempfile; "
        "tempfile.mkstemp = lambda *a, **k: "
        "(_ for _ in ()).throw(RuntimeError('temporary files forbidden')); "
        "ns = runpy.run_path(sys.argv[1]); "
        "print(ns['jinja2'].__version__); "
        "print(ns['_yaml_module']().__version__); "
        "print(ns['_yaml_module']().__with_libyaml__); "
        "print(ns['_Templater']().render_string('hello {{ name }}', {'name': 'world'})); "
        "print(ns['_f_from_yaml']('enabled: true\\nitems:\\n  - one\\n  - two'))"
    )

    proc = subprocess.run(
        [sys.executable, "-S", "-c", probe, str(agent)],
        capture_output=True,
        text=True,
        env=env,
    )

    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.splitlines() == [
        "2.11.3",
        "5.3.1",
        "False",
        "hello world",
        "{'enabled': True, 'items': ['one', 'two']}",
    ]


def test_accelerator_classification_is_compile_time_when_possible():
    assert _classify_accelerator(
        "ansible.builtin.command", {"_raw_params": "printf ok"}, None
    ) == "always"
    assert _classify_accelerator(
        "command", {"_raw_params": "printf {{ value }}"}, None
    ) == "dynamic"
    assert _classify_accelerator(
        "file", {"path": "/tmp/x", "state": "directory", "recurse": True}, None
    ) == "always"
    assert _classify_accelerator(
        "ansible.builtin.systemd",
        {"name": "cron.service", "state": "started", "enabled": True}, None,
    ) == "always"
    assert _classify_accelerator(
        "systemd", {"name": "cron", "state": "started", "daemon_reload": True},
        None,
    ) is None
    assert _classify_accelerator(
        "apt",
        {
            "pkg": ["mosquitto", "openhab2"],
            "state": "absent",
            "purge": True,
            "autoclean": True,
            "autoremove": True,
        },
        None,
    ) == "always"
    assert _classify_accelerator(
        "apt", {"pkg": ["mosquitto"], "state": "present"}, None
    ) is None
    # A literal loop does not change the supported argument shape.
    assert _classify_accelerator(
        "command", {"_raw_params": "printf ok"}, [1, 2]
    ) == "always"


def test_legacy_command_warn_classification_tracks_ansible_support(monkeypatch):
    from ansiroll import loader

    args = {"_raw_params": "apt-get clean", "warn": False}
    monkeypatch.setattr(loader, "_legacy_command_warn_supported", lambda: True)
    assert loader._classify_accelerator("command", args, None) == "always"

    monkeypatch.setattr(loader, "_legacy_command_warn_supported", lambda: False)
    assert loader._classify_accelerator("command", args, None) is None


def test_generated_agent_loads_accelerator_from_bundle_under_python_s(tmp_path):
    destination = tmp_path / "created-by-accelerator"
    task = {
        "type": "task", "uuid": "accelerated-1", "name": "accelerated file",
        "action": "ansible.builtin.file", "special": None,
        "args": {"path": str(destination), "state": "directory"},
        "accelerator": "always", "when": [], "loop": None,
        "loop_var": "item", "vars": {}, "become": False,
    }
    stat_task = {
        "type": "task", "uuid": "accelerated-2", "name": "accelerated stat",
        "action": "ansible.builtin.stat", "special": None,
        "args": {"path": str(destination / "missing")},
        "accelerator": "always", "when": [], "loop": None,
        "loop_var": "item", "vars": {}, "become": False,
    }
    play = {
        "name": "accelerated", "hosts": "localhost", "vars": {},
        "tasks": [task, stat_task], "handlers": [], "gather_facts": False,
    }
    agent = tmp_path / "accelerated-agent.py"
    agent.write_text(_render_source([play], {}, ""))
    env = dict(os.environ)
    env.update({"PYTHONPATH": "", "ANSIROLL_ACCELERATED_MODULES": "file,stat"})

    proc = subprocess.run(
        [sys.executable, "-S", str(agent)], capture_output=True, text=True, env=env
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert destination.is_dir()


@pytest.mark.parametrize("action", ["ansible.builtin.stat", "shell"])
def test_total_static_accelerator_replaces_official_module(action):
    task = {
        "type": "task",
        "action": action,
        "accelerator": "always",
        "args": {"path": "/tmp/example"},
        "async_val": 0,
    }
    play = {"tasks": [task], "handlers": [], "gather_facts": False}

    actions = _accelerated_only_actions(
        [play], {action}
    )
    _mark_required_accelerators([play], actions)

    assert actions == {action}
    assert task["accelerator"] == "required"


@pytest.mark.parametrize(
    "task_update",
    [
        {"accelerator": "dynamic"},
        {"async_val": 10},
        {"fallback": True},
    ],
)
def test_non_total_accelerator_call_keeps_official_module(task_update):
    task = {
        "type": "task",
        "action": "ansible.builtin.stat",
        "accelerator": "always",
        "args": {"path": "/tmp/example"},
        "async_val": 0,
    }
    task.update(task_update)
    play = {"tasks": [task], "handlers": [], "gather_facts": False}

    assert _accelerated_only_actions(
        [play], {"ansible.builtin.stat"}
    ) == set()


def test_fixed_variables_specialize_dynamic_accelerator_without_rewriting_args():
    task = {
        "type": "task",
        "action": "ansible.builtin.stat",
        "accelerator": "dynamic",
        "args": {"path": "{{ root }}/{{ filename }}"},
    }
    play = {"tasks": [task], "handlers": []}

    count = _specialize_accelerators(
        [play], {"root": "/tmp", "filename": "example"}
    )

    assert count == 1
    assert task["accelerator"] == "always"
    assert task["args"] == {"path": "{{ root }}/{{ filename }}"}


def test_generated_agent_yaml_filters_work_under_agent_bootstrap():
    # Drive the real AGENT_BOOTSTRAP: it reads a length-prefixed source frame
    # from stdin, execs it without __file__, then calls agent_main().
    import struct
    from ansiroll.runtime import AGENT_BOOTSTRAP

    source = _render_source([], {}, "") + (
        "\n\ndef agent_main():\n"
        "    print(_f_from_yaml('a: 1'))\n"
        "    print(_f_to_yaml({'a': 1}), end='')\n"
    )
    payload = source.encode("utf-8")
    env = dict(os.environ)
    env["PYTHONPATH"] = ""
    proc = subprocess.run(
        [sys.executable, "-S", "-c", AGENT_BOOTSTRAP],
        input=struct.pack(">I", len(payload)) + payload,
        capture_output=True,
        env=env,
    )

    assert proc.returncode == 0, proc.stderr.decode()
    assert proc.stdout.decode().splitlines() == ["{'a': 1}", "a: 1"]


@pytest.mark.parametrize("path, expected", [
    ("{% set path = '/tmp/file' %}{{ path }}", 1),
    ("{{ '/tmp/file' if range(1) | list else '/tmp/other' }}", 1),
    ("{{ '/tmp/file' if range(1) | list else '/tmp/other:path' }}", 0),
    ("{{ '/tmp/file' if range and range(1) | list else '/tmp/other' }}", 0),
    ("{% for path in ['/tmp/file'] %}{{ path }}{% endfor %}", 1),
    ("{% macro lookup(name) %}{{ name }}{% endmacro %}{{ lookup('/tmp/file') }}", 1),
    ("{% set path = '/tmp/file' | lower %}{{ path }}", 0),
    ("{% set path = inventory_dir | default('/tmp/file') %}{{ path }}", 0),
    ("{{ alias }}", 0),
    ("{{ lookup('vars', 'path', default='/tmp/file') }}", 0),
])
def test_accelerator_specialization_distinguishes_jinja_locals_from_runtime_inputs(path, expected):
    task = {"type": "task", "action": "ansible.builtin.stat",
            "accelerator": "dynamic", "args": {"path": path}}
    variables = {"alias": "{{ inventory_dir | default('/tmp/file') }}"}

    assert _specialize_accelerators([{"tasks": [task]}], variables) == expected
    assert task["accelerator"] == ("always" if expected else "dynamic")


@pytest.mark.parametrize("layer", ["vars", "role_defaults", "include_params"])
def test_accelerator_specialization_preserves_runtime_shadowing_of_jinja_globals(layer):
    task = {
        "type": "task", "action": "ansible.builtin.stat", "accelerator": "dynamic",
        "args": {"path": "{{ '/tmp/file' if range(1) | list else '/tmp/other' }}"},
        layer: {"range": "runtime_value"},
    }
    assert _specialize_accelerators([{"tasks": [task]}], {}) == 0
    assert task["accelerator"] == "dynamic"


def test_accelerator_specialization_preserves_loop_binding_in_local_assignment():
    task = {
        "type": "task", "action": "ansible.builtin.stat", "accelerator": "dynamic",
        "loop": ["/tmp/file"], "loop_var": "path",
        "args": {"path": "{% set selected = path %}{{ selected }}"},
    }
    assert _specialize_accelerators([{"tasks": [task]}], {"path": "/tmp/other"}) == 0
    assert task["accelerator"] == "dynamic"


def test_accelerator_specialization_validates_native_branch_value(monkeypatch):
    from ansiroll import runtime

    monkeypatch.setattr(runtime, "_ANSIROLL_CORE_VERSION", "2.16.11")
    task = {
        "type": "task", "action": "ansible.builtin.slurp", "accelerator": "dynamic",
        "args": {"src": "{{ '42' if range(1) | list else '/tmp/other' }}"},
    }
    play = {"tasks": [task], "controller_config": {"DEFAULT_JINJA2_NATIVE": True}}
    assert _specialize_accelerators([play], {}) == 0
    assert task["accelerator"] == "dynamic"
