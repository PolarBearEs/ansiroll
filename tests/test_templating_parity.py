"""Templating safety regressions, checked against real ansible-playbook.

Each playbook runs under ansible-playbook (linear) and as a compiled
standalone script; debug messages and the recap must match.
"""

import json
import locale
import os
import re
import shlex
import subprocess
import sys
from textwrap import indent

import pytest

from tests import ansible_playbook_command, ansiroll_compile_command, parity_pythonpath

pytest.importorskip("ansible")

from ansible import constants as C  # noqa: E402
from ansible.release import __version__  # noqa: E402
from packaging.version import Version

from ansiroll.compiler import compile_playbook  # noqa: E402
from ansiroll.loader import parse_playbook  # noqa: E402

MODERN_TEMPLATING = Version(__version__) >= Version("2.19")
LEGACY_SETUP = Version(__version__) < Version("2.12")

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
RECAP_RE = re.compile(
    r"ok=(\d+)\s+changed=(\d+)\s+unreachable=(\d+)\s+failed=(\d+)\s+"
    r"skipped=(\d+)\s+rescued=(\d+)\s+ignored=(\d+)"
)
MSG_RE = re.compile(r'^\s*"msg": (".*"),?\s*$', re.M)


def _env():
    env = dict(os.environ)
    env["PYTHONPATH"] = parity_pythonpath(ROOT)
    env["ANSIBLE_COLLECTIONS_PATH"] = os.path.join(ROOT, "collections")
    env["ANSIBLE_DEPRECATION_WARNINGS"] = "False"
    env["ANSIBLE_NOCOLOR"] = "1"
    env.pop("ANSIBLE_STRATEGY", None)
    return env


def _summary(text, stderr=""):
    recap = RECAP_RE.search(text)
    assert recap, text + stderr
    return [json.loads(m) for m in MSG_RE.findall(text)], recap.groups()


def _ansible(playbook, cwd, strategy=None, *, diff=False, check=False, interpreter=sys.executable, raw=False):
    env = _env()
    if strategy is not None:
        env["ANSIBLE_STRATEGY"] = strategy
    proc = subprocess.run(
        ansible_playbook_command() + (["--diff"] if diff else []) + (["--check"] if check else [])
        + ["-i", "localhost,", "-c", "local",
         "-e", json.dumps({"ansible_python_interpreter": interpreter}), str(playbook)],
        cwd=str(cwd), env=env, capture_output=True, text=True, timeout=120,
    )
    return proc if raw else _summary(proc.stdout, proc.stderr)


def _ansiroll(playbook, cwd, *, raw=False):
    src, _ = compile_playbook(str(playbook))
    script = cwd / "compiled.py"
    script.write_text(src)
    proc = subprocess.run(
        [sys.executable, str(script)],
        cwd=str(cwd), env=_env(), capture_output=True, text=True,
    )
    return proc if raw else _summary(proc.stdout + "\n" + proc.stderr)


def _write(tmp_path, playbook, files=None):
    for name, text in (files or {}).items():
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    path = tmp_path / "play.yml"
    path.write_text(playbook)
    return path


def _assert_parity(tmp_path, playbook, files=None, use_strategy=False):
    path = _write(tmp_path, playbook, files)
    expected = _ansible(path, tmp_path)
    if use_strategy:
        actual = _ansible(path, tmp_path, strategy="ansiroll.core.ansiroll")
    else:
        actual = _ansiroll(path, tmp_path)
    assert actual == expected
    return expected


@pytest.mark.parametrize("use_strategy", [False, True], ids=["standalone", "strategy"])
@pytest.mark.parametrize("native", [False, True], ids=["non-native", "native"])
def test_now_alias_respects_native_templating(tmp_path, monkeypatch, use_strategy, native):
    monkeypatch.setenv("ANSIBLE_JINJA2_NATIVE", str(native))
    if not MODERN_TEMPLATING:
        monkeypatch.setattr(C, "DEFAULT_JINJA2_NATIVE", native)
    messages, _ = _assert_parity(tmp_path, """
- hosts: localhost
  gather_facts: false
  vars:
    stamp: "{{ now(utc=true).replace(year=2024, month=2, day=29, hour=1, minute=2, second=3, microsecond=456000) }}"
    alias: "{{ stamp }}"
  tasks:
    - debug:
        msg: "alias={{ alias.split()[0] if alias is string else alias.year }}"
    - debug:
        msg: "inline={{ now(utc=true).replace(year=2024).year }}"
    - debug:
        msg: "time={{ alias }}"
    - debug:
        msg: "loop={{ item.split()[0] if item is string else item.year }}"
      loop:
        - "{{ alias }}"
      loop_control:
        label: "time={{ item }}"
""", use_strategy=use_strategy)
    part = "2024" if MODERN_TEMPLATING or native else "2024-02-29"
    assert messages == ["alias=" + part, "inline=2024", "time=2024-02-29 01:02:03.456000", "loop=" + part]


@pytest.mark.parametrize("use_strategy", [False, True], ids=["standalone", "strategy"])
def test_to_datetime_filter_supports_formats_and_arithmetic(tmp_path, use_strategy):
    messages, _ = _assert_parity(tmp_path, """
- hosts: localhost
  gather_facts: false
  tasks:
    - debug:
        msg: "seconds={{ ('2024-02-29 01:02:03' | to_datetime - '2024-02-29 01:00:00' | to_datetime).total_seconds() }}"
    - debug:
        msg: "year={{ ('29/02/2024' | ansible.builtin.to_datetime(format='%d/%m/%Y')).year }}"
""", use_strategy=use_strategy)
    assert messages == ["seconds=123.0", "year=2024"]


@pytest.mark.skipif(not MODERN_TEMPLATING, reason="Core 2.19+ propagates undefined filter arguments")
@pytest.mark.parametrize("use_strategy", [False, True], ids=["standalone", "strategy"])
def test_to_datetime_filter_propagates_undefined_arguments(tmp_path, use_strategy):
    messages, _ = _assert_parity(tmp_path, """
- hosts: localhost
  gather_facts: false
  tasks:
    - debug:
        msg: "{{ missing_stamp | to_datetime | default('missing input') }}"
    - debug:
        msg: "{{ '2024-02-29 01:02:03' | ansible.builtin.to_datetime(format=missing_format) | default('missing format') }}"
""", use_strategy=use_strategy)
    assert messages == ["missing input", "missing format"]


@pytest.mark.skipif(MODERN_TEMPLATING, reason="checks legacy non-native rendering")
@pytest.mark.parametrize("use_strategy", [False, True], ids=["standalone", "strategy"])
def test_to_datetime_filter_finalizes_legacy_non_native_results(tmp_path, monkeypatch, use_strategy):
    monkeypatch.setenv("ANSIBLE_JINJA2_NATIVE", "False")
    messages, recap = _assert_parity(tmp_path, """
- hosts: localhost
  gather_facts: false
  vars:
    value: '2024-02-29 01:02:03'
    stamp: "{{ value | to_datetime }}"
    stamps: "{{ [value | to_datetime] }}"
    difference: "{{ value | to_datetime - '2024-02-29 01:00:00' | to_datetime }}"
    day: "{{ (value | to_datetime).date() }}"
    time: "{{ (value | to_datetime).time() }}"
  tasks:
    - debug:
        msg: "strings={{ stamp is string }},{{ stamps is string }},{{ difference is string }},{{ day is string }},{{ time is string }}"
    - debug:
        msg: "{{ [value | to_datetime, missing_stamp] }}"
      ignore_errors: true
    - debug:
        msg: "{{ [value | to_datetime, 'invalid' | to_datetime] }}"
      ignore_errors: true
""", use_strategy=use_strategy)
    expected = ["strings=True,True,True,True,True"]
    ignored = "2"
    if Version(__version__) < Version("2.13"):
        expected.append("[datetime.datetime(2024, 2, 29, 1, 2, 3), AnsibleUndefined]")
        ignored = "1"
    assert messages == expected
    assert recap == ("3", "0", "0", "0", "0", "0", ignored)


@pytest.mark.skipif(Version(__version__) < Version("2.14"), reason="Core 2.14+ initializes the CLI locale")
@pytest.mark.parametrize("use_strategy", [False, True], ids=["standalone", "strategy"])
def test_to_datetime_filter_uses_environment_time_locale(tmp_path, monkeypatch, use_strategy):
    previous = locale.setlocale(locale.LC_TIME)
    locale_name = "es_ES.UTF-8"
    try:
        locale.setlocale(locale.LC_TIME, locale_name)
    except locale.Error:
        pytest.skip("Spanish time locale unavailable")
    finally:
        locale.setlocale(locale.LC_TIME, previous)
    monkeypatch.setenv("LC_ALL", locale_name)
    playbook = """
- hosts: localhost
  gather_facts: false
  tasks:
    - debug:
        msg: "month={{ ('29 febrero 2024' | to_datetime('%d %B %Y')).month }}"
"""
    if use_strategy:
        # A mixed play uses the selected interpreter to launch the agent.
        wrapper = tmp_path / "agent-python"
        wrapper.write_text("#!/bin/sh\nunset LC_ALL\nexport LC_TIME=C\nexec "
                           + shlex.quote(sys.executable) + ' "$@"\n')
        wrapper.chmod(0o755)
        path = _write(tmp_path, playbook + "    - stat: {path: /etc/passwd}\n")
        expected = _ansible(path, tmp_path, interpreter=str(wrapper))
        actual = _ansible(path, tmp_path, strategy="ansiroll.core.ansiroll", interpreter=str(wrapper))
        assert actual == expected
        messages, _ = actual
    else:
        messages, _ = _assert_parity(tmp_path, playbook)
    assert messages == ["month=2"]


def test_to_datetime_filter_uses_controller_timezone(tmp_path, monkeypatch):
    monkeypatch.setenv("TZ", "EST5EDT")
    wrapper = tmp_path / "agent-python"
    wrapper.write_text("#!/bin/sh\nexport TZ=UTC0\nexec " + shlex.quote(sys.executable) + ' "$@"\n')
    wrapper.chmod(0o755)
    path = _write(tmp_path, """
- hosts: localhost
  gather_facts: false
  tasks:
    - debug:
        msg: "hour={{ ('2024-02-29 12:00:00 EST' | to_datetime('%Y-%m-%d %H:%M:%S %Z')).hour }}"
    - stat: {path: "{{ playbook_dir }}"}
""")
    expected = _ansible(path, tmp_path, interpreter=str(wrapper))
    assert expected[0] == ["hour=12"]
    assert _ansible(path, tmp_path, strategy="ansiroll.core.ansiroll", interpreter=str(wrapper)) == expected


@pytest.mark.parametrize("use_strategy", [False, True], ids=["standalone", "strategy"])
@pytest.mark.parametrize("custom_path", [True, False], ids=["custom", "omit"])
def test_implicit_setup_respects_gather_subset_and_fact_path(tmp_path, monkeypatch, use_strategy, custom_path):
    monkeypatch.setenv("ANSIROLL_FAST_FACTS", "1")
    facts = tmp_path / "facts"
    messages, _ = _assert_parity(tmp_path, """
- hosts: localhost
  gather_facts: true
  gather_subset: ['!all', '!min', local]
  fact_path: FACT_PATH
  tasks:
    - debug:
        msg: "{{ 'full' if ansible_facts.distribution is defined else 'subset' }}/{{ (ansible_local | default({})).get('ansiroll_setup_probe', {}).get('value', 'missing') }}"
""".replace("FACT_PATH", json.dumps(str(facts) if custom_path else "{{ omit }}")), {
        "facts/ansiroll_setup_probe.fact": '{"value":"custom"}\n',
    }, use_strategy=use_strategy)
    assert messages == ["subset/custom" if custom_path else "subset/missing"]


@pytest.mark.parametrize("use_strategy", [False, True], ids=["standalone", "strategy"])
def test_implicit_setup_applies_templated_module_defaults(tmp_path, use_strategy):
    messages, _ = _assert_parity(tmp_path, """
- hosts: localhost
  gather_facts: true
  vars:
    setup_defaults:
      filter: DISTRIBUTION_FILTER
  module_defaults:
    SETUP_ACTION: "{{ setup_defaults }}"
  tasks:
    - debug:
        msg: "{{ 'filtered' if ansible_facts.distribution is defined and ansible_facts.hostname is undefined else 'unfiltered' }}"
""".replace("SETUP_ACTION", "setup" if LEGACY_SETUP else "ansible.builtin.setup").replace(
        "DISTRIBUTION_FILTER", "ansible_distribution" if LEGACY_SETUP else "[ansible_distribution]"),
        use_strategy=use_strategy)
    assert messages == ["filtered"]


@pytest.mark.skipif(not MODERN_TEMPLATING, reason="older cores set an implicit gather_subset override")
@pytest.mark.parametrize("use_strategy", [False, True], ids=["standalone", "strategy"])
def test_implicit_setup_arguments_override_module_defaults(tmp_path, use_strategy):
    messages, _ = _assert_parity(tmp_path, """
- hosts: localhost
  gather_facts: true
  module_defaults:
    ansible.builtin.setup:
      gather_subset: ['!all', '!min']
  tasks:
    - debug:
        msg: "{{ 'full' if ansible_facts.distribution is defined else 'subset' }}"

- hosts: localhost
  gather_facts: true
  gather_subset: [all]
  module_defaults:
    ansible.builtin.setup:
      gather_subset: "{{ intentionally_undefined_and_overridden }}"
  tasks:
    - debug:
        msg: "{{ 'full' if ansible_facts.distribution is defined else 'subset' }}"
""", use_strategy=use_strategy)
    assert messages == ["subset", "full"]


@pytest.mark.skipif(not MODERN_TEMPLATING, reason="older cores eagerly render module default mappings")
@pytest.mark.parametrize("use_strategy", [False, True], ids=["standalone", "strategy"])
def test_implicit_setup_copies_only_live_default_mapping_members(tmp_path, use_strategy):
    messages, _ = _assert_parity(tmp_path, """
- hosts: localhost
  gather_facts: true
  gather_subset: [all]
  vars:
    setup_defaults:
      gather_subset: "{{ missing_and_overridden }}"
      filter: [ansible_distribution, "{{ extra_filter | default(omit) }}"]
  module_defaults:
    ansible.builtin.setup: "{{ setup_defaults }}"
  tasks:
    - debug:
        msg: "{{ 'filtered' if ansible_facts.distribution is defined and ansible_facts.hostname is undefined else 'unfiltered' }}"
""", use_strategy=use_strategy)
    assert messages == ["filtered"]


@pytest.mark.skipif(not MODERN_TEMPLATING, reason="older cores eagerly render module default mappings")
@pytest.mark.parametrize("use_strategy", [False, True], ids=["standalone", "strategy"])
def test_implicit_gather_action_defaults_take_precedence_over_setup_defaults(tmp_path, use_strategy):
    messages, _ = _assert_parity(tmp_path, """
- hosts: localhost
  gather_facts: true
  module_defaults:
    ansible.builtin.gather_facts:
      filter: [ansible_distribution]
    ansible.builtin.setup:
      filter: "{{ missing_and_overridden }}"
  tasks:
    - debug:
        msg: "{{ 'filtered' if ansible_facts.distribution is defined and ansible_facts.hostname is undefined else 'unfiltered' }}"
""", use_strategy=use_strategy)
    assert messages == ["filtered"]


@pytest.mark.skipif(LEGACY_SETUP, reason="uses the modern setup action name")
@pytest.mark.parametrize("use_strategy", [False, True], ids=["standalone", "strategy"])
def test_implicit_gather_action_consumes_parallel_and_drops_null_options(tmp_path, use_strategy):
    # Core 2.12–2.15 used true for synchronous dispatch, even with just one fact module.
    parallel = Version(__version__) < Version("2.16")
    messages, _ = _assert_parity(tmp_path, """
- hosts: localhost
  gather_facts: true
  gather_subset: ['!all', '!min', distribution, platform]
  module_defaults:
    ansible.builtin.gather_facts:
      parallel: PARALLEL
      filter: null
    ansible.builtin.setup:
      filter: [ansible_distribution]
  tasks:
    - debug:
        msg: "{{ 'filtered' if ansible_facts.distribution is defined and ansible_facts.hostname is undefined else 'unfiltered' }}"
""".replace("PARALLEL", json.dumps(parallel)), use_strategy=use_strategy)
    assert messages == ["filtered"]


@pytest.mark.parametrize("use_strategy", [False, True], ids=["standalone", "strategy"])
@pytest.mark.parametrize("value", ["none", "omit"])
def test_implicit_setup_applies_setup_default_after_explicit_empty_value(tmp_path, monkeypatch, use_strategy, value):
    if not MODERN_TEMPLATING:
        if LEGACY_SETUP or not use_strategy or value != "none":
            pytest.skip("only modern Core has the same omit and null semantics in both launch modes")
        monkeypatch.setenv("ANSIBLE_JINJA2_NATIVE", "true")
    messages, _ = _assert_parity(tmp_path, """
- hosts: localhost
  gather_facts: true
  fact_path: "{{ EMPTY_VALUE }}"
  module_defaults:
    ansible.builtin.gather_facts:
      fact_path: "{{ playbook_dir }}/gather"
    ansible.builtin.setup:
      fact_path: "{{ playbook_dir }}/setup"
  tasks:
    - debug:
        msg: "{{ ansible_local.probe.value }}"
""".replace("EMPTY_VALUE", value),
        {"setup/probe.fact": '{"value":"setup"}', "gather/probe.fact": '{"value":"gather"}'},
        use_strategy=use_strategy)
    assert messages == ["setup"]


@pytest.mark.skipif(MODERN_TEMPLATING, reason="modern Core does not eagerly render overridden defaults")
def test_implicit_setup_eagerly_renders_legacy_defaults(tmp_path):
    path = _write(tmp_path, """
- hosts: localhost
  gather_facts: true
  gather_subset: [all]
  module_defaults:
    SETUP_ACTION:
      gather_subset: "{{ undefined_setup_default }}"
  tasks: []
""".replace("SETUP_ACTION", "setup" if LEGACY_SETUP else "ansible.builtin.setup"))
    _, expected = _ansible(path, tmp_path)
    _, result = _ansiroll(path, tmp_path)
    assert expected[3] == "1"
    assert result == expected


@pytest.mark.parametrize("use_strategy", [False, True], ids=["standalone", "strategy"])
@pytest.mark.parametrize("fail_on_undefined", [True, False], ids=["strict", "keep-undefined"])
def test_implicit_setup_validates_unrelated_defaults_on_legacy_core(
        tmp_path, monkeypatch, use_strategy, fail_on_undefined):
    if MODERN_TEMPLATING and not fail_on_undefined:
        pytest.skip("modern Core does not offer the legacy undefined-variable setting")
    if not MODERN_TEMPLATING:
        monkeypatch.setenv("ANSIBLE_ERROR_ON_UNDEFINED_VARS", str(fail_on_undefined))
    _, recap = _assert_parity(tmp_path, """
- hosts: localhost
  gather_subset: ['!all', '!min', distribution]
  module_defaults:
    COPY_ACTION:
      owner: "{{ undefined_copy_owner }}"
      group: "{{ [undefined_copy_group] }}"
  tasks: []
""".replace("COPY_ACTION", "copy" if LEGACY_SETUP else "ansible.builtin.copy"),
        use_strategy=use_strategy)
    assert recap[3] == ("1" if fail_on_undefined and not MODERN_TEMPLATING else "0")


@pytest.mark.skipif(MODERN_TEMPLATING, reason="modern Core doesn't eagerly template unrelated defaults")
@pytest.mark.parametrize("active", [False, True])
@pytest.mark.parametrize("via_alias", [False, True])
def test_legacy_setup_rejects_uncaptured_lookups_if_called(tmp_path, monkeypatch, active, via_alias):
    from ansiroll.runtime import Runtime

    call = 'query("fixture_lookup")'
    expression = '{{ %s if use_lookup else "inactive" }}' % ("fixture_alias" if via_alias else call)
    path = _write(tmp_path, """
- hosts: localhost
  vars:
    fixture_alias: '{{ CALL }}'
  module_defaults:
    COPY_ACTION:
      content: EXPRESSION
  tasks: []
""".replace("CALL", call).replace("COPY_ACTION", "copy" if LEGACY_SETUP else "ansible.builtin.copy")
       .replace("EXPRESSION", json.dumps(expression)))
    plays, _ = parse_playbook(str(path))
    frames = []
    runtime = Runtime({}, "", {"inventory_hostname": "localhost"}, extra_vars={"use_lookup": active},
                      on_result=frames.append)
    calls = []
    runtime.templater._lookup_loaded["fixture_lookup"] = lambda terms, variables: calls.append(terms) or ["ordinary"]
    monkeypatch.setattr(runtime, "run_module", lambda *a, **kw: {"ansible_facts": {}})
    # Exercise the plain strings that the standalone artifact deserializes.
    runtime.run_play(json.loads(json.dumps(plays[0])))
    assert not calls
    assert runtime.failed == active
    if active:
        assert "uncaptured controller lookup 'fixture_lookup'" in frames[0]["result"]["msg"]
    else:
        assert runtime.templater.render_string("{{ %s }}" % call, runtime.ctx()) == ["ordinary"]


@pytest.mark.skipif(MODERN_TEMPLATING, reason="modern Core doesn't use the legacy undefined setting")
@pytest.mark.parametrize("native", [False, True])
@pytest.mark.parametrize("access", ["optional_owner", "opts.owner", "lookup('vars', 'optional_owner')"])
def test_legacy_setup_keeps_nested_undefined_alias_sources(tmp_path, monkeypatch, native, access):
    monkeypatch.setenv("ANSIBLE_ERROR_ON_UNDEFINED_VARS", "False")
    monkeypatch.setenv("ANSIBLE_JINJA2_NATIVE", str(native))
    expression = "{{ 'used alias' if ACCESS is defined else missing_fallback | mandatory }}".replace("ACCESS", access)
    _, recap = _assert_parity(tmp_path, """
- hosts: localhost
  gather_subset: ['!all', '!min', distribution]
  vars:
    optional_owner: '{{ missing_owner }}'
    opts:
      owner: '{{ missing_owner }}'
  module_defaults:
    COPY_ACTION:
      owner: EXPRESSION
  tasks: []
""".replace("COPY_ACTION", "copy" if LEGACY_SETUP else "ansible.builtin.copy")
       .replace("EXPRESSION", json.dumps(expression)))
    assert recap[3] == "0"


@pytest.mark.skipif(MODERN_TEMPLATING or Version(__version__) < Version("2.15.2"),
                    reason="legacy Core that detects inline custom delimiters")
@pytest.mark.parametrize("native", [False, True])
def test_legacy_setup_keeps_only_header_body_when_alias_is_undefined(tmp_path, monkeypatch, native):
    monkeypatch.setenv("ANSIBLE_ERROR_ON_UNDEFINED_VARS", "False")
    monkeypatch.setenv("ANSIBLE_JINJA2_NATIVE", str(native))
    _, recap = _assert_parity(tmp_path, """
- hosts: localhost
  gather_subset: ['!all', '!min', distribution]
  vars:
    flag: |-
      #jinja2:variable_start_string:'[[', variable_end_string:']]'
      [[ missing_flag ]]
  module_defaults:
    ansible.builtin.copy:
      content: '{{ "valid" if flag == "[[ missing_flag ]]" else missing | mandatory }}'
  tasks: []
""")
    assert recap[3] == "0"


@pytest.mark.skipif(MODERN_TEMPLATING or LEGACY_SETUP, reason="legacy Core using qualified gather_facts defaults")
@pytest.mark.parametrize(("expression", "expected_failure"), [
    ('{{ lookup("file", "missing-setup-fixture.txt", errors="ignore") }}', None),
    ('{{ lookup("file", "missing-setup-fixture.txt", errors="warn") }}', None),
    ("{{ null_fixture }}\n", "0"),
], ids=["ignored-file", "warned-file", "bare-null"])
def test_legacy_gather_defaults_preserve_null_rendering(tmp_path, monkeypatch, expression, expected_failure):
    monkeypatch.setenv("ANSIBLE_JINJA2_NATIVE", "False")
    _, recap = _assert_parity(tmp_path, """
- hosts: localhost
  gather_subset: ['!all', '!min', distribution]
  vars:
    null_fixture: null
  module_defaults:
    ansible.builtin.gather_facts:
      gather_timeout: EXPRESSION
  tasks: []
""".replace("EXPRESSION", json.dumps(expression)))
    # Core versions differ on converting the empty lookup result to a timeout.
    if expected_failure is not None:
        assert recap[3] == expected_failure


@pytest.mark.skipif(MODERN_TEMPLATING, reason="modern Core doesn't eagerly template unrelated defaults")
@pytest.mark.parametrize(("expression", "expected_failure"), [
    ("{{ 'Synthetic note' | comment('cblock') }}", "0"),
    ("{{ 'a' | ansible.builtin.regex_replace('a', 'b') }}", "0"),
    ("{{ 'a' | ansible.legacy.regex_replace('a', 'b') }}",
     "0" if Version(__version__) >= Version("2.14") else "1"),
    ("{{ 'Synthetic note' | ansible.legacy.comment }}",
     "0" if Version(__version__) >= Version("2.14") else "1"),
    ("{# unterminated", "1"),
    ("{# {{ unused_comment_name | mandatory }} #}", "0"),
    ("#jinja2:variable_start_string:'[[', variable_end_string:']]'\n[[ missing_owner ]]",
     "1" if Version(__version__) >= Version("2.15.2") else "0"),
    ("#jinja2:variable_start_string:'[[', variable_end_string:']]'\n[[ 'Synthetic note' | comment ]]", "0"),
])
def test_legacy_setup_renders_unrelated_default_template_syntax(tmp_path, expression, expected_failure):
    _, recap = _assert_parity(tmp_path, """
- hosts: localhost
  gather_subset: ['!all', '!min', distribution]
  module_defaults:
    COPY_ACTION:
      content: EXPRESSION
  tasks: []
""".replace("COPY_ACTION", "copy" if LEGACY_SETUP else "ansible.builtin.copy")
       .replace("EXPRESSION", json.dumps(expression)))
    assert recap[3] == expected_failure


@pytest.mark.skipif(MODERN_TEMPLATING or Version(__version__) < Version("2.15.2"),
                    reason="legacy Core that detects inline custom delimiters")
def test_legacy_setup_renders_mapping_defaults_with_custom_delimiters(tmp_path):
    messages, _ = _assert_parity(tmp_path, """
- hosts: localhost
  gather_subset: ['!all', '!min', distribution]
  vars:
    setup_args: {filter: FILTER}
  module_defaults:
    SETUP_ACTION: |-
      #jinja2:variable_start_string:'[[', variable_end_string:']]'
      [[ setup_args ]]
  tasks:
    - debug:
        msg: "{{ 'filtered' if ansible_facts.distribution is defined and ansible_facts.distribution_version is undefined else 'unfiltered' }}"
""".replace("SETUP_ACTION", "setup" if LEGACY_SETUP else "ansible.builtin.setup")
       .replace("FILTER", "ansible_distribution" if LEGACY_SETUP else "[ansible_distribution]"))
    assert messages == ["filtered"]


@pytest.mark.skipif(MODERN_TEMPLATING or Version(__version__) < Version("2.15.2"),
                    reason="legacy Core that detects inline custom delimiters")
@pytest.mark.parametrize(("value", "type_test"), [("'23' | string", "string"), ("'23'", "number")])
def test_legacy_native_setup_preserves_explicit_strings_in_inline_headers(tmp_path, monkeypatch, value, type_test):
    monkeypatch.setenv("ANSIBLE_JINJA2_NATIVE", "True")
    _, recap = _assert_parity(tmp_path, """
- hosts: localhost
  gather_subset: ['!all', '!min', distribution]
  vars:
    flag: |-
      #jinja2:variable_start_string:'[[', variable_end_string:']]'
      [[ VALUE ]]
  module_defaults:
    ansible.builtin.copy:
      content: '{{ "valid" if flag is TYPE_TEST else missing | mandatory }}'
  tasks: []
""".replace("VALUE", value).replace("TYPE_TEST", type_test))
    assert recap[3] == "0"


@pytest.mark.skipif(MODERN_TEMPLATING or Version(__version__) < Version("2.15.2"),
                    reason="legacy Core with inline custom delimiters")
@pytest.mark.parametrize("native", [False, True])
@pytest.mark.parametrize("header", [False, True])
def test_legacy_setup_converts_aliases_and_json_literals(tmp_path, monkeypatch, native, header):
    monkeypatch.setenv("ANSIBLE_JINJA2_NATIVE", str(native))
    value = "'23' | string" if native else "'[true, null]'"
    template = "{{ alias }}"
    if header:
        template = "#jinja2:variable_start_string:'[[', variable_end_string:']]'\n[[ alias ]]"
    _, recap = _assert_parity(tmp_path, """
- hosts: localhost
  gather_subset: ['!all', '!min', distribution]
  vars:
    alias: ALIAS
    flag: FLAG
  module_defaults:
    ansible.builtin.copy:
      content: '{{ "valid" if flag is TYPE_TEST else missing | mandatory }}'
  tasks: []
""".replace("ALIAS", json.dumps("{{ " + value + " }}"))
       .replace("FLAG", json.dumps(template)).replace("TYPE_TEST", "string" if native else "sequence and flag is not string"))
    assert recap[3] == "0"


@pytest.mark.skipif(MODERN_TEMPLATING, reason="legacy Core eagerly templates unrelated defaults")
def test_legacy_setup_keeps_backslash_in_lookup_filename(tmp_path):
    _, recap = _assert_parity(tmp_path, r"""
- hosts: localhost
  gather_subset: ['!all', '!min', distribution]
  module_defaults:
    ansible.builtin.copy:
      content: >-
        {{ lookup('file', 'probe\name.txt') }}
  tasks: []
""", {"probe\\name.txt": "fixture\n"})
    assert recap[3] == "0"


@pytest.mark.skipif(MODERN_TEMPLATING or Version(__version__) < Version("2.15.2"),
                    reason="legacy Core that detects inline custom delimiters")
def test_legacy_setup_reports_invalid_inline_delimiters_at_gathering(tmp_path):
    path = _write(tmp_path, """
- hosts: localhost
  module_defaults:
    ansible.builtin.copy:
      content: |-
        #jinja2:variable_start_string:None
        {{ 'synthetic' }}
  tasks: []
""")
    _, recap = _ansiroll(path, tmp_path)
    assert recap[3] == "1"


@pytest.mark.skipif(MODERN_TEMPLATING, reason="modern Core doesn't eagerly template unrelated defaults")
@pytest.mark.parametrize("condition", ["literal", "header", "undefined-alias", "null-alias", "spaced-null-alias",
                                      "non-native-boolean", "native-number"])
def test_legacy_setup_limits_controller_lookup_values_to_setup(tmp_path, monkeypatch, condition):
    from ansiroll.runtime import Runtime

    via_header = condition == "header"
    if via_header and Version(__version__) < Version("2.15.2"):
        pytest.skip("Core doesn't detect inline custom delimiters")
    monkeypatch.setenv("ANSIROLL_SETUP_FIXTURE", "synthetic")
    monkeypatch.setenv("ANSIROLL_SETUP_UNUSED_FIXTURE", "unused")
    check = "flag"
    flag = "#jinja2:variable_start_string:'[[', variable_end_string:']]'\n[[ false ]]" if via_header else False
    if condition == "undefined-alias":
        monkeypatch.setenv("ANSIBLE_ERROR_ON_UNDEFINED_VARS", "False")
        flag = "{{ missing_flag }}"
        check = "not (flag | default(false))"
    if condition in ("null-alias", "spaced-null-alias"):
        monkeypatch.setenv("ANSIBLE_JINJA2_NATIVE", "False")
        spaced = condition == "spaced-null-alias"
        flag = " {{ none }} " if spaced else "{{ none }}"
        check = "flag != '  '" if spaced else "flag != ''"
    if condition == "non-native-boolean":
        monkeypatch.setenv("ANSIBLE_JINJA2_NATIVE", "False")
        flag = "{{ 'False' }}"
    if condition == "native-number":
        monkeypatch.setenv("ANSIBLE_JINJA2_NATIVE", "True")
        flag, check = "{{ '0' }}", "flag != 0"
    value = "lookup('env', 'ANSIROLL_SETUP_FIXTURE')"
    expression = "'unused branch' if %s else ('captured' if %s == 'synthetic' else missing | mandatory)" % (check, value)
    if via_header:
        expression = "#jinja2:variable_start_string:'[[', variable_end_string:']]'\n[[ %s ]]" % expression
    else:
        expression = "{{ %s }}" % expression
    path = _write(tmp_path, """
- hosts: localhost
  vars:
    flag: FLAG
    literal: !unsafe |-
      #jinja2:variable_start_string:'[[', variable_end_string:']]'
      [[ lookup('env', 'ANSIROLL_SETUP_UNUSED_FIXTURE') ]]
  module_defaults:
    COPY_ACTION:
      content: EXPRESSION
      owner: '{{ literal }}'
  tasks: []
""".replace("COPY_ACTION", "copy" if LEGACY_SETUP else "ansible.builtin.copy")
       .replace("FLAG", json.dumps(flag)).replace("EXPRESSION", json.dumps(expression)))
    plays, _ = parse_playbook(str(path))
    play = plays[0]
    assert "ANSIROLL_SETUP_FIXTURE" not in play.get("controller_env", {})
    assert play["gather_setup_scope"]["controller_lookups"]["env_values"] == {"ANSIROLL_SETUP_FIXTURE": "synthetic"}
    monkeypatch.delenv("ANSIROLL_SETUP_FIXTURE")
    runtime = Runtime({}, "", {"inventory_hostname": "localhost"})
    monkeypatch.setattr(runtime, "run_module", lambda *a, **kw: {"ansible_facts": {}})
    runtime.run_play(json.loads(json.dumps(play)))
    assert not runtime.failed
    assert runtime.templater.render_string("{{ lookup('env', key) }}",
                                          runtime.ctx({"key": "ANSIROLL_SETUP_FIXTURE"})) == ""


@pytest.mark.skipif(MODERN_TEMPLATING, reason="modern Core doesn't eagerly template unrelated defaults")
@pytest.mark.parametrize("native", [False, True])
def test_legacy_setup_preserves_text_and_configured_null(tmp_path, monkeypatch, native):
    monkeypatch.setenv("ANSIBLE_JINJA2_NATIVE", str(native))
    check = "alias is none"
    if Version(__version__) >= Version("2.14"):
        monkeypatch.setenv("ANSIBLE_NULL_REPRESENTATION", "configured-null")
        check = "alias == 'configured-null'"
    formatted_type = "NativeJinjaText" if native or Version(__version__) >= Version("2.13") else "str"
    check += " and newline == expected_newline and (formatted | type_debug) == '%s'" % formatted_type
    if not native:
        check += " and padded == ' False ' and tuple_text == '(1, 2)'"
    _, recap = _assert_parity(tmp_path, """
- hosts: localhost
  gather_subset: ['!all', '!min', distribution]
  vars:
    input_null: null
    alias: "{{ input_null }}"
    newline: "{{ 'hello' }}\\n"
    expected_newline: "hello\\n"
    formatted: "{{ 23 | string }}"
    padded: " {{ false }} "
    tuple_text: "{{ (1, 2) }}"
  module_defaults:
    COPY_ACTION:
      content: EXPRESSION
  tasks: []
""".replace("COPY_ACTION", "copy" if LEGACY_SETUP else "ansible.builtin.copy")
       .replace("EXPRESSION", json.dumps("{{ 'valid' if %s else missing | mandatory }}" % check)))
    assert recap[3] == "0"


@pytest.mark.skipif(MODERN_TEMPLATING, reason="legacy Core can leave undefined templates unevaluated")
def test_native_setup_stops_before_evaluating_later_template_segments(tmp_path, monkeypatch):
    monkeypatch.setenv("ANSIBLE_JINJA2_NATIVE", "True")
    monkeypatch.setenv("ANSIBLE_ERROR_ON_UNDEFINED_VARS", "False")
    _, recap = _assert_parity(tmp_path, """
- hosts: localhost
  gather_subset: ['!all', '!min', distribution]
  module_defaults:
    COPY_ACTION:
      content: "{{ missing_first }} / {{ missing_second | mandatory }}"
  tasks: []
""".replace("COPY_ACTION", "copy" if LEGACY_SETUP else "ansible.builtin.copy"))
    assert recap[3] == "0"


@pytest.mark.skipif(MODERN_TEMPLATING, reason="legacy Core setup lookup wrapping")
@pytest.mark.parametrize("native", [False, True])
@pytest.mark.parametrize("plain", [False, True, None], ids=["wrapped", "explicit-plain", "controller-default"])
def test_legacy_setup_retains_unsafe_lookup_text(tmp_path, monkeypatch, native, plain):
    monkeypatch.setenv("ANSIBLE_JINJA2_NATIVE", str(native))
    monkeypatch.setenv("ANSIROLL_SETUP_UNSAFE_FIXTURE", "synthetic")
    if plain is None:
        config = tmp_path / "ansible.cfg"
        config.write_text("[defaults]\nallow_unsafe_lookups = True\n")
        monkeypatch.setenv("ANSIBLE_CONFIG", str(config))
        get_config_value = C.config.get_config_value
        monkeypatch.setattr(C.config, "get_config_value", lambda name, *args, **kwargs:
                            True if name == "DEFAULT_ALLOW_UNSAFE_LOOKUPS"
                            else get_config_value(name, *args, **kwargs))
    expected_plain = plain is not False
    option = "" if plain is None else ", allow_unsafe=" + str(plain).lower()
    _, recap = _assert_parity(tmp_path, """
- hosts: localhost
  gather_subset: ['!all', '!min', distribution]
  vars:
    alias: "{{ lookup('env', 'ANSIROLL_SETUP_UNSAFE_FIXTURE'OPTION)MEMBER }}"
  module_defaults:
    COPY_ACTION:
      content: >-
        {{ 'valid' if alias | type_debug == 'EXPECTED'
           and query('env', 'ANSIROLL_SETUP_UNSAFE_FIXTURE'OPTION)[0] | type_debug == 'EXPECTED'
           else missing | mandatory }}
  tasks: []
""".replace("COPY_ACTION", "copy" if LEGACY_SETUP else "ansible.builtin.copy")
       .replace("OPTION", option).replace("MEMBER", "[0]" if expected_plain else "")
       .replace("EXPECTED", "str" if expected_plain else "AnsibleUnsafeText"))
    assert recap[3] == "0"


@pytest.mark.skipif(MODERN_TEMPLATING, reason="legacy setup validates unrelated module defaults")
def test_legacy_setup_config_lookup_skips_a_missing_setting(tmp_path):
    _, recap = _assert_parity(tmp_path, """
- hosts: localhost
  gather_subset: ['!all', '!min', distribution]
  module_defaults:
    COPY_ACTION:
      content: >-
        {{ 'valid' if query('config', 'ANSIROLL_ABSENT_FIXTURE_SETTING', on_missing='skip') == []
           else missing | mandatory }}
  tasks: []
""".replace("COPY_ACTION", "copy" if LEGACY_SETUP else "ansible.builtin.copy"))
    assert recap[3] == "0"


@pytest.mark.skipif(MODERN_TEMPLATING or Version(__version__) < Version("2.16"),
                    reason="legacy setup with plugin config origins")
def test_legacy_setup_replays_scoped_config_with_origin(tmp_path):
    _, recap = _assert_parity(tmp_path, """
- hosts: localhost
  gather_subset: ['!all', '!min', distribution]
  vars:
    ansible_remote_tmp: REMOTE_TMP
  module_defaults:
    ansible.builtin.copy:
      content: >-
        {{ 'valid' if query('config', 'remote_tmp', plugin_type='shell', plugin_name='sh',
                            show_origin=true)[0][0] == ansible_remote_tmp
           and query('config', 'remote_tmp', plugin_type='shell', plugin_name='sh',
                     show_origin=true)[0][1] == 'var: ansible_remote_tmp'
           and query('config', 'remote_tmp', on_missing='skip') == []
           else missing | mandatory }}
  tasks: []
""".replace("REMOTE_TMP", json.dumps(str(tmp_path / "remote-tmp"))))
    assert recap[3] == "0"


@pytest.mark.skipif(MODERN_TEMPLATING or Version(__version__) < Version("2.13"),
                    reason="legacy setup with env lookup defaults")
@pytest.mark.parametrize("fail_on_undefined", [True, False])
def test_legacy_setup_env_undefined_default_raises_before_comparison(tmp_path, monkeypatch, fail_on_undefined):
    monkeypatch.delenv("ANSIROLL_ABSENT_SETUP_ENV", raising=False)
    monkeypatch.setenv("ANSIBLE_ERROR_ON_UNDEFINED_VARS", str(fail_on_undefined))
    _, recap = _assert_parity(tmp_path, """
- hosts: localhost
  gather_subset: ['!all', '!min', distribution]
  module_defaults:
    ansible.builtin.copy:
      content: "{{ query('env', 'ANSIROLL_ABSENT_SETUP_ENV', default=undef(), errors='ignore') is none }}"
  tasks: []
""")
    assert recap[3] == ("1" if fail_on_undefined else "0")


@pytest.mark.skipif(MODERN_TEMPLATING, reason="legacy setup eagerly renders unrelated defaults")
@pytest.mark.parametrize("scope_alias", [False, True], ids=["literal", "variables"])
def test_legacy_setup_captures_global_config_when_plugin_scope_is_inactive(tmp_path, scope_alias):
    scope = ("plugin_type='shell', plugin_name='sh'" if LEGACY_SETUP
             else "plugin_type=none, plugin_name=none")
    if scope_alias:
        scope = "plugin_type=scope_type, plugin_name=scope_name"
    _, recap = _assert_parity(tmp_path, """
- hosts: localhost
  gather_subset: ['!all', '!min', distribution]
  vars:
    scope_type: null
    scope_name: null
  module_defaults:
    COPY_ACTION:
      content: >-
        {{ 'valid' if query('config', 'DEFAULT_FORKS', SCOPE)[0] is number
           else missing | mandatory }}
  tasks: []
""".replace("COPY_ACTION", "copy" if LEGACY_SETUP else "ansible.builtin.copy").replace("SCOPE", scope))
    assert recap[3] == "0"


@pytest.mark.skipif(MODERN_TEMPLATING or LEGACY_SETUP, reason="legacy setup with plugin-scoped config")
@pytest.mark.parametrize("plugin_scope,failures", [
    ("plugin_type='shell', plugin_name='ansiroll_missing_shell_fixture'", "0"),
    ("plugin_type='ansiroll_invalid_fixture_type', plugin_name='sh'", "1"),
    ("plugin_type='shell'", "1"),
    ("plugin_type='shell', plugin_name=false", "0"),
    ("plugin_type=false, plugin_name=false", "1"),
])
def test_legacy_setup_replays_scoped_config_error_policy(tmp_path, plugin_scope, failures):
    _, recap = _assert_parity(tmp_path, """
- hosts: localhost
  gather_subset: ['!all', '!min', distribution]
  module_defaults:
    ansible.builtin.copy:
      content: >-
        {{ 'valid' if query('config', 'remote_tmp', SCOPE, errors='ignore') == []
           else missing | mandatory }}
  tasks: []
""".replace("SCOPE", plugin_scope))
    assert recap[3] == failures


@pytest.mark.skipif(not MODERN_TEMPLATING, reason="modern Core handles scoped lookup option errors")
@pytest.mark.parametrize("plugin_scope", [
    "plugin_type='shell', plugin_name='ansiroll_missing_shell_fixture'",
    "plugin_type='ansiroll_invalid_fixture_type', plugin_name='sh'",
    "plugin_type='shell'",
])
def test_implicit_setup_honors_modern_scoped_config_error_modes(tmp_path, plugin_scope):
    _, recap = _assert_parity(tmp_path, """
- hosts: localhost
  gather_subset: ['!all', '!min', distribution]
  module_defaults:
    ansible.builtin.setup:
      filter: >-
        {{ ['ansible_distribution'] if query('config', 'remote_tmp', SCOPE, errors='ignore') == []
           else missing | mandatory }}
  tasks: []
""".replace("SCOPE", plugin_scope))
    assert recap[3] == "0"


@pytest.mark.skipif(not MODERN_TEMPLATING, reason="modern Core defers scoped lookup errors")
@pytest.mark.parametrize("consume", [False, True], ids=["discarded", "consumed"])
def test_implicit_setup_defers_modern_scoped_config_failures(tmp_path, consume):
    lookup = "query('config', 'remote_tmp', plugin_type='shell')"
    if consume:
        expression = "{{ ['ansible_distribution'] if " + lookup + " is none else [] }}"
    else:
        expression = "{% set unused = " + lookup + " %}{{ ['ansible_distribution'] }}"
    _, recap = _assert_parity(tmp_path, """
- hosts: localhost
  gather_subset: ['!all', '!min', distribution]
  module_defaults:
    ansible.builtin.setup:
      filter: FILTER_EXPRESSION
  tasks: []
""".replace("FILTER_EXPRESSION", json.dumps(expression)))
    assert recap[3] == ("1" if consume else "0")


@pytest.mark.skipif(MODERN_TEMPLATING, reason="legacy setup lookup return shapes")
def test_legacy_setup_preserves_local_lookup_results(tmp_path):
    _, recap = _assert_parity(tmp_path, """
- hosts: localhost
  gather_subset: ['!all', '!min', distribution]
  module_defaults:
    COPY_ACTION:
      content: >-
        {{ 'valid' if lookup('list', 1, 2) == [1, 2] and lookup('list') == []
           and query('dict', 'fixture', errors='ignore') == []
           else missing | mandatory }}
  tasks: []
""".replace("COPY_ACTION", "copy" if LEGACY_SETUP else "ansible.builtin.copy"))
    assert recap[3] == "0"


@pytest.mark.skipif(MODERN_TEMPLATING or Version(__version__) < Version("2.14"),
                    reason="legacy defaults with qualified Ansible tests")
@pytest.mark.parametrize("namespace", ["ansible.builtin", "ansible.legacy"])
def test_legacy_setup_resolves_qualified_tests(tmp_path, namespace):
    _, recap = _assert_parity(tmp_path, """
- hosts: localhost
  gather_subset: ['!all', '!min', distribution]
  module_defaults:
    ansible.builtin.copy:
      content: "{{ 'valid' if 'foo' is NAMESPACE.match('f') else missing | mandatory }}"
  tasks: []
""".replace("NAMESPACE", namespace))
    assert recap[3] == "0"


@pytest.mark.skipif(MODERN_TEMPLATING or Version(__version__) < Version("2.14"),
                    reason="legacy setup with qualified local plugins")
def test_legacy_setup_resolves_custom_only_qualified_plugins(tmp_path):
    _, recap = _assert_parity(tmp_path, """
- hosts: localhost
  gather_subset: ['!all', '!min', distribution]
  module_defaults:
    ansible.builtin.copy:
      content: >-
        {{ 'valid' if 'text' | ansible.legacy.fixture_setup_upper is ansible.legacy.fixture_setup_uppercase
           else missing | mandatory }}
  tasks: []
""", files={
        "filter_plugins/fixture_setup_upper.py": """
class FilterModule:
    def filters(self):
        return {'fixture_setup_upper': lambda value: value.upper()}
""",
        "test_plugins/fixture_setup_uppercase.py": """
class TestModule:
    def tests(self):
        return {'fixture_setup_uppercase': lambda value: value == 'TEXT'}
""",
    })
    assert recap[3] == "0"


@pytest.mark.skipif(MODERN_TEMPLATING or Version(__version__) < Version("2.13"),
                    reason="Core 2.13 through 2.18 convert non-native macro output")
def test_legacy_non_native_setup_converts_macro_results(tmp_path, monkeypatch):
    monkeypatch.setenv("ANSIBLE_JINJA2_NATIVE", "False")
    _, recap = _assert_parity(tmp_path, """
- hosts: localhost
  gather_subset: ['!all', '!min', distribution]
  module_defaults:
    COPY_ACTION:
      content: >-
        {% macro flag() %}{{ false }}{% endmacro %}
        {{ 'valid' if flag() is boolean else missing | mandatory }}
  tasks: []
""".replace("COPY_ACTION", "copy" if LEGACY_SETUP else "ansible.builtin.copy"))
    assert recap[3] == "0"


@pytest.mark.skipif(Version(__version__) >= Version("2.12"), reason="only older cores use legacy setup")
@pytest.mark.parametrize("use_strategy", [False, True], ids=["standalone", "strategy"])
def test_implicit_setup_honors_legacy_module_default_names(tmp_path, use_strategy):
    messages, _ = _assert_parity(tmp_path, """
- hosts: localhost
  gather_facts: true
  module_defaults:
    setup:
      filter: ansible_distribution
  tasks:
    - debug:
        msg: "{{ 'filtered' if ansible_facts.distribution is defined and ansible_facts.hostname is undefined else 'unfiltered' }}"
""", use_strategy=use_strategy)
    assert messages == ["filtered"]


@pytest.mark.parametrize("use_strategy", [False, True], ids=["standalone", "strategy"])
def test_implicit_setup_defaults_read_public_role_vars(tmp_path, use_strategy):
    messages, _ = _assert_parity(tmp_path, """
- hosts: localhost
  gather_facts: true
  roles: [settings]
  module_defaults:
    SETUP_ACTION:
      filter: "{{ fact_filter }}"
  tasks:
    - debug:
        msg: "{{ 'filtered' if ansible_facts.distribution is defined and ansible_facts.hostname is undefined else 'unfiltered' }}"
""".replace("SETUP_ACTION", "setup" if LEGACY_SETUP else "ansible.builtin.setup"), {
        "roles/settings/defaults/main.yml": (
            "fact_filter: ansible_distribution\n" if LEGACY_SETUP else "fact_filter: [ansible_distribution]\n"),
        "roles/settings/tasks/main.yml": "[]\n",
    }, use_strategy=use_strategy)
    assert messages == ["filtered"]


def test_strategy_setup_defaults_use_the_host_selected_vars_file(tmp_path):
    messages, _ = _assert_parity(tmp_path, """
- hosts: localhost
  gather_facts: true
  vars:
    fact_filter: [ansible_hostname]
  vars_files: ['site-{{ inventory_hostname }}.yml']
  module_defaults:
    SETUP_ACTION:
      filter: "{{ fact_filter }}"
  tasks:
    - debug:
        msg: "{{ 'filtered' if ansible_facts.distribution is defined and ansible_facts.hostname is undefined else 'unfiltered' }}"
""".replace("SETUP_ACTION", "setup" if LEGACY_SETUP else "ansible.builtin.setup"), {
        "site-localhost.yml": (
            "fact_filter: ansible_distribution\n" if LEGACY_SETUP else "fact_filter: [ansible_distribution]\n"),
    }, use_strategy=True)
    assert messages == ["filtered"]


@pytest.mark.parametrize("use_strategy", [False, True], ids=["standalone", "strategy"])
@pytest.mark.parametrize("plugin", ["file", "ansible.builtin.file"])
def test_implicit_setup_default_uses_controller_file_lookup(tmp_path, use_strategy, plugin):
    messages, _ = _assert_parity(tmp_path, """
- hosts: localhost
  gather_facts: true
  module_defaults:
    SETUP_ACTION:
      filter: 'FILTER_EXPRESSION'
  tasks:
    - debug:
        msg: "{{ 'filtered' if ansible_facts.distribution is defined and ansible_facts.hostname is undefined else 'unfiltered' }}"
""".replace("SETUP_ACTION", "setup" if LEGACY_SETUP else "ansible.builtin.setup").replace(
        "FILTER_EXPRESSION", ('{{ lookup("PLUGIN", "fact-filter.txt") }}' if LEGACY_SETUP
                              else '{{ [lookup("PLUGIN", "fact-filter.txt")] }}').replace("PLUGIN", plugin)),
        {"files/fact-filter.txt": "ansible_distribution\n"}, use_strategy=use_strategy)
    assert messages == ["filtered"]


@pytest.mark.parametrize("mode", ["ignore", "warn", "strict"])
@pytest.mark.parametrize("invocation", ["lookup", "query", "wantlist"])
def test_implicit_setup_replays_missing_controller_file(tmp_path, monkeypatch, mode, invocation):
    if mode == "strict" and not MODERN_TEMPLATING:
        monkeypatch.setenv("ANSIBLE_ERROR_ON_UNDEFINED_VARS", "False")
    call = "query" if invocation == "query" else "lookup"
    options = ", wantlist=True" if invocation == "wantlist" else ""
    found = "None" if invocation == "lookup" else "[]"
    fallback = "'ansible_distribution'" if LEGACY_SETUP else "['ansible_distribution']"
    expression = '{{ (%s("file", "present.txt", "missing.txt", errors="%s"%s) == %s) | ternary(%s, omit) }}' % (
        call, mode, options, found, fallback)
    path = _write(tmp_path, """
- hosts: localhost
  module_defaults:
    SETUP_ACTION:
      filter: FILTER_EXPRESSION
  tasks:
    - debug:
        msg: "{{ 'filtered' if ansible_facts.distribution is defined and ansible_facts.hostname is undefined else 'unfiltered' }}"
""".replace("SETUP_ACTION", "setup" if LEGACY_SETUP else "ansible.builtin.setup")
       .replace("FILTER_EXPRESSION", json.dumps(expression)),
        {"files/present.txt": "ansible_hostname\n"})

    expected = _ansible(path, tmp_path)
    script = tmp_path / "compiled.py"
    script.write_text(compile_playbook(str(path))[0])
    # The runner must use the controller's result even if a target file exists.
    (tmp_path / "files/missing.txt").write_text("ansible_hostname\n")
    proc = subprocess.run([sys.executable, str(script)], cwd=tmp_path,
                          env=_env(), capture_output=True, text=True, timeout=30)
    assert _summary(proc.stdout, proc.stderr) == expected
    if mode == "strict":
        assert expected[1][3] == "1"
        assert "missing.txt" in proc.stdout
    else:
        assert expected[0] == ["filtered"]
        assert sum(line.startswith("[WARNING]:") and "missing.txt" in line for line in proc.stderr.splitlines()) == (
            1 if mode == "warn" else 0)


@pytest.mark.skipif(MODERN_TEMPLATING, reason="modern Core doesn't eagerly template unrelated defaults")
def test_legacy_setup_deduplicates_file_warnings_across_lookup_aliases(tmp_path):
    path = _write(tmp_path, """
- hosts: localhost
  gather_subset: ['!all', '!min', distribution]
  module_defaults:
    COPY_ACTION:
      content: >-
        {{ [lookup('file', 'missing-alias-fixture.txt', errors='warn'),
            lookup('ansible.builtin.file', 'missing-alias-fixture.txt', errors='warn')] }}
  tasks: []
""".replace("COPY_ACTION", "copy" if LEGACY_SETUP else "ansible.builtin.copy"))
    script = tmp_path / "compiled.py"
    script.write_text(compile_playbook(str(path))[0])
    proc = subprocess.run([sys.executable, str(script)], cwd=tmp_path,
                          env=_env(), capture_output=True, text=True, timeout=30)
    assert _summary(proc.stdout, proc.stderr)[1][3] == "0"
    assert sum(line.startswith("[WARNING]:") and "missing-alias-fixture.txt" in line
               for line in proc.stderr.splitlines()) == 1


@pytest.mark.parametrize(("lookup", "term", "errors", "branch"), [
    pytest.param("lookup", '"missing-fact-path.txt"', None, "true", id="default-strict"),
    pytest.param("query", '"missing-fact-path.txt"', "strict", "true", id="explicit-strict"),
    pytest.param("q", "path_name | lower", None, "true", id="uncaptured-strict-success"),
    pytest.param("q", "path_name | lower", "ignore", "true", id="uncaptured-ignore"),
    pytest.param("lookup", "path_name | lower", "warn", "true", id="uncaptured-warn"),
    pytest.param("q", '"missing-fact-path.txt"', "ignore", "true", id="ignore"),
    pytest.param("lookup", '"missing-fact-path.txt"', "warn", "true", id="warn"),
    pytest.param("lookup", '"missing-fact-path.txt"', None, "false", id="unused-branch"),
])
def test_implicit_setup_discarded_file_lookup(tmp_path, lookup, term, errors, branch):
    args = '"ansible.builtin.file", ' + term
    if errors is not None:
        args += ', errors=' + json.dumps(errors)
    source = f"{{% if {branch} %}}{{% set unused = {lookup}({args}) %}}{{% endif %}}empty-fact-path"
    computed_term = term == "path_name | lower"
    filename = "available-fact-path.txt" if computed_term else "missing-fact-path.txt"
    messages, recap = _assert_parity(tmp_path, """
- hosts: localhost
  gather_facts: true
  gather_subset: ['!all', '!min', local]
  vars:
    path_name: FILENAME
  module_defaults:
    SETUP_ACTION:
      fact_path: FACT_PATH_EXPRESSION
  tasks:
    - debug: {msg: gathered}
""".replace("SETUP_ACTION", "setup" if LEGACY_SETUP else "ansible.builtin.setup").replace(
        "FACT_PATH_EXPRESSION", json.dumps(source)).replace("FILENAME", filename),
        {"files/available-fact-path.txt": "unused fixture\n"})
    failed = not MODERN_TEMPLATING and not computed_term and branch == "true" and errors in (None, "strict")
    assert recap[3] == ("1" if failed else "0")
    assert messages == ([] if failed else ["gathered"])


@pytest.mark.parametrize("consume", [False, True], ids=["discarded-identity", "used-identity"])
def test_implicit_setup_file_lookup_failure_follows_use_of_identity_result(tmp_path, consume):
    lookup = "lookup('file', 'inert-missing-fixture.txt') is none"
    if consume:
        expression = "{% if " + lookup + " %}first-empty-fact-path{% else %}second-empty-fact-path{% endif %}"
    else:
        expression = "{% set unused = " + lookup + " %}empty-fact-path"
    messages, recap = _assert_parity(tmp_path, """
- hosts: localhost
  gather_facts: true
  gather_subset: ['!all', '!min', local]
  module_defaults:
    SETUP_ACTION:
      fact_path: FACT_PATH_EXPRESSION
  tasks:
    - debug: {msg: gathered}
""".replace("SETUP_ACTION", "setup" if LEGACY_SETUP else "ansible.builtin.setup")
       .replace("FACT_PATH_EXPRESSION", json.dumps(expression)))
    failed = consume or not MODERN_TEMPLATING
    assert recap[3] == ("1" if failed else "0")
    assert messages == ([] if failed else ["gathered"])


def test_implicit_setup_cannot_suppress_uncaptured_controller_file(tmp_path):
    path = _write(tmp_path, """
- hosts: localhost
  vars:
    filter_file: target.txt
  module_defaults:
    SETUP_ACTION:
      filter: '{{ query("file", filter_file | lower, errors="ignore") or ["ansible_distribution"] }}'
  tasks: []
""".replace("SETUP_ACTION", "setup" if LEGACY_SETUP else "ansible.builtin.setup"))
    script = tmp_path / "compiled.py"
    script.write_text(compile_playbook(str(path))[0])
    (tmp_path / "target.txt").write_text("ansible_hostname\n")
    proc = subprocess.run([sys.executable, str(script)], cwd=tmp_path,
                          env=_env(), capture_output=True, text=True, timeout=30)
    assert proc.returncode != 0
    assert "setup requires an uncaptured controller file 'target.txt'" in proc.stdout


def test_implicit_setup_file_lookup_with_null_rstrip(tmp_path):
    contents = "payload \t\n\n"
    lookup = 'lookup("file", "strip-null.txt", rstrip=none)'
    selected = f'"ansible_distribution" if {lookup} | length == {len(contents.rstrip())} else "ansible_hostname"'
    expression = "{{ " + (selected if LEGACY_SETUP else f"[{selected}]") + " }}"
    messages, _ = _assert_parity(tmp_path, """
- hosts: localhost
  gather_facts: true
  module_defaults:
    SETUP_ACTION:
      filter: 'FILTER_EXPRESSION'
  tasks:
    - debug:
        msg: "{{ 'distribution' if ansible_facts.distribution is defined else 'hostname' }}"
""".replace("SETUP_ACTION", "setup" if LEGACY_SETUP else "ansible.builtin.setup")
                  .replace("FILTER_EXPRESSION", expression),
        {"files/strip-null.txt": contents})
    assert messages == ["distribution" if Version(__version__) >= Version("2.14") else "hostname"]


@pytest.mark.skipif(MODERN_TEMPLATING, reason="legacy setup validates unrelated lookup results")
def test_legacy_setup_vars_lookup_resolves_magic_mapping(tmp_path):
    _, recap = _assert_parity(tmp_path, """
- hosts: localhost
  gather_subset: ['!all', '!min', distribution]
  vars:
    label: "{{ 'ready' }}"
  module_defaults:
    COPY_ACTION:
      content: >-
        {{ 'ok' if query('vars', 'vars')[0].label == 'ready' and vars.label != 'ready'
           else missing | mandatory }}
  tasks: []
""".replace("COPY_ACTION", "copy" if LEGACY_SETUP else "ansible.builtin.copy"))
    assert recap[3] == "0"


@pytest.mark.skipif(MODERN_TEMPLATING, reason="legacy setup eagerly templates unrelated defaults")
@pytest.mark.parametrize(("mode", "nested"), [
    ("strict", False), ("warn", False), ("ignore", False), ("warn", True), ("ignore", True),
])
def test_legacy_setup_magic_vars_lookup_handles_outer_error_mode(tmp_path, monkeypatch, mode, nested):
    monkeypatch.setenv("ANSIBLE_JINJA2_NATIVE", "True")
    monkeypatch.setattr(C, "DEFAULT_JINJA2_NATIVE", True)
    failure = "{{ lookup('file', 'missing-fixture.txt') }}"
    if nested:
        variables = {"label": {"inner": [failure]}, "primary": "present"}
        value = "(query('vars', 'vars', errors=mode) | first | default({}))"
    else:
        variables = {"label": failure, "primary": "present"}
        value = "(lookup('vars', 'vars', errors=mode) or {})"
    expression = ("{% set mode = " + json.dumps(mode) + " %}{% set mapping = " + value + " %}")
    if nested:
        expression += "{{ 'ready' if mapping.get('primary') is none else missing | mandatory }}"
    else:
        expression += "{{ 'ready' if mapping.items() | list | length == 0 else missing | mandatory }}"
    play = {
        "hosts": "localhost",
        "gather_subset": ["!all", "!min", "distribution"],
        "vars": variables,
        "module_defaults": {"copy" if LEGACY_SETUP else "ansible.builtin.copy": {"content": expression}},
        "tasks": [{"debug": {"msg": "gathered"}}],
    }
    path = _write(tmp_path, json.dumps([play]))
    linear = _ansible(path, tmp_path, raw=True)
    standalone = _ansiroll(path, tmp_path, raw=True)
    expected = _summary(linear.stdout, linear.stderr)
    assert expected[1][3] == ("1" if mode == "strict" else "0")
    assert _summary(standalone.stdout, standalone.stderr) == expected
    warning = " ".join(linear.stderr.split())
    assert ("lookup plugin 'vars'" in warning or
            "Lookup failed but the error is being ignored" in warning) == (mode == "warn")
    assert ("lookup plugin 'vars' failed" in standalone.stderr) == (mode == "warn")
    plays, _ = parse_playbook(str(path))
    failures = plays[0]["gather_setup_scope"]["controller_lookups"]["file_errors"]["file"]
    assert set(failures) == {"missing-fixture.txt"}


@pytest.mark.skipif(MODERN_TEMPLATING, reason="legacy setup resolves aliases in the magic vars lookup")
def test_legacy_setup_magic_vars_captures_computed_file_sibling(tmp_path):
    play_dir = tmp_path / "play"
    play_dir.mkdir()
    (play_dir / "local-fixture").write_text("from sibling")
    play = {
        "hosts": "localhost",
        "gather_subset": ["!all", "!min", "distribution"],
        "vars": {
            "primary": "present",
            "sibling": "{{ lookup('file', ' local-fixture ' | trim) }}",
        },
        "module_defaults": {"copy" if LEGACY_SETUP else "ansible.builtin.copy": {
            "content": "{% set mapping = lookup('vars', 'vars', errors='ignore') %}"
                       "{{ 'ready' if mapping.get('primary') == 'present' else missing | mandatory }}",
        }},
        "tasks": [{"debug": {"msg": "gathered"}}],
    }
    _, recap = _assert_parity(play_dir, json.dumps([play]))
    assert recap[3] == "0"

    # Computed names must still resolve within the authored roots.
    (tmp_path / "outside-fixture").write_text("outside")
    play["vars"]["sibling"] = "{{ lookup('file', ' ../outside-fixture ' | trim) }}"
    path = _write(play_dir, json.dumps([play]))
    plays, _ = parse_playbook(str(path))
    lookups = plays[0]["gather_setup_scope"]["controller_lookups"]
    assert "../outside-fixture" not in lookups.get("file", {}).get("file", {})


@pytest.mark.skipif(MODERN_TEMPLATING, reason="legacy setup resolves aliases in the magic vars lookup")
def test_legacy_setup_captures_only_the_assigned_file_lookup_name(tmp_path):
    expression = ("{% set filename = 'selected.txt' %}"
                  "{{ 'ready' if lookup('file', filename | default('unused.txt')) == 'selected' "
                  "else missing | mandatory }}")
    play = {
        "hosts": "localhost",
        "gather_subset": ["!all", "!min", "distribution"],
        "module_defaults": {"copy" if LEGACY_SETUP else "ansible.builtin.copy": {"content": expression}},
        "tasks": [{"debug": {"msg": "gathered"}}],
    }
    files = {"files/selected.txt": "selected\n", "files/unused.txt": "unused\n"}
    path = _write(tmp_path, json.dumps([play]), files)
    plays, _ = parse_playbook(str(path))
    captured = plays[0]["gather_setup_scope"]["controller_lookups"]["file"]["file"]
    assert set(captured) == {"selected.txt"}
    assert _assert_parity(tmp_path, json.dumps([play]), files)[0] == ["gathered"]


@pytest.mark.skipif(MODERN_TEMPLATING, reason="legacy setup resolves aliases in the magic vars lookup")
@pytest.mark.parametrize(("method", "mode"), [
    ("items", None), ("values", None), ("items", "warn"), ("values", "ignore"),
])
def test_legacy_setup_magic_vars_lookup_returns_mapping_views(tmp_path, method, mode):
    _, recap = _assert_parity(tmp_path, """
- hosts: localhost
  gather_subset: ['!all', '!min', distribution]
  module_defaults:
    COPY_ACTION:
      content: >-
        {{ 'ready' if lookup('vars', 'vars' MODE).METHOD()[0] is undefined
           else missing | mandatory }}
  tasks: []
""".replace("COPY_ACTION", "copy" if LEGACY_SETUP else "ansible.builtin.copy")
       .replace("METHOD", method).replace(" MODE", ", errors=" + repr(mode) if mode else ""))
    assert recap[3] == "0"


@pytest.mark.skipif(MODERN_TEMPLATING, reason="legacy setup resolves aliases in the magic vars lookup")
@pytest.mark.parametrize(("assignment", "member", "captured"), [
    ("", "query('vars', 'vars')[0].label", {"selected.txt"}),
    ("", "q('vars', 'vars')[0][selected_key].text", {"nested.txt", "other.txt", "selected.txt"}),
    ("", "lookup('vars', 'vars').label", {"selected.txt"}),
    ("{% set vars_map = lookup('vars', 'vars') %}", "vars_map.label", {"selected.txt"}),
    ("{% set vars_list = query('vars', 'vars') %}{% set vars_map = vars_list[0] %}",
     "vars_map[selected_key].text", {"nested.txt", "other.txt", "selected.txt"}),
    ("{% set rows = query('vars', 'vars') %}{% set i = 0 %}{% set index = i %}",
     "rows[index].label", {"selected.txt"}),
    ("{% if selected_key == 'nested' %}{% set rows = query('vars', 'vars') %}"
     "{% else %}{% set rows = [] %}{% endif %}{% set i = 0 %}",
     "rows[i].label", {"selected.txt"}),
    ("{% set mapping = lookup('vars', 'vars') if true else {} %}",
     "mapping.copy().get('nested').text", {"nested.txt", "selected.txt"}),
    ("{% set mapping = lookup('vars', 'vars') if selected_key == 'nested' else {} %}",
     "mapping.get('nested').text", {"nested.txt"}),
    ("{% set mapping = lookup('vars', 'vars') %}{% set chosen = mapping.get('nested') %}",
     "chosen.text", {"nested.txt"}),
    ("{% set mapping = lookup('vars', 'vars') %}{% set cloned = dict(mapping) %}",
     "cloned.nested.text", {"nested.txt", "selected.txt"}),
    ("{% set mapping = lookup('vars', 'vars') %}",
     "mapping.copy().get('nested').text", {"nested.txt", "selected.txt"}),
    ("{% set mapping = lookup('vars', 'vars') %}{% set copied = dict(mapping) %}{% set key = 'nested' %}",
     "copied.copy()[key].text", {"nested.txt", "selected.txt"}),
    ("{% set mapping = lookup('vars', 'vars') %}",
     "dict(mapping, nested={'text': 13}).get('nested').text", {"selected.txt"}),
])
def test_legacy_setup_captures_file_lookups_reached_through_magic_vars(tmp_path, assignment, member, captured):
    playbook = """
- hosts: localhost
  gather_subset: ['!all', '!min', distribution]
  vars:
    selected_key: nested
    label: "{{ lookup('file', 'selected.txt') | length }}"
    nested:
      text: "{{ lookup('file', 'nested.txt') | length }}"
    alternate:
      text: "{{ lookup('file', 'other.txt') | length }}"
  module_defaults:
    COPY_ACTION:
      content: CONTENT
  tasks: []
""".replace("COPY_ACTION", "copy" if LEGACY_SETUP else "ansible.builtin.copy")
    expression = assignment + "{{ 'kept' if " + member + " | int == 13 else missing | mandatory }}"
    path = _write(tmp_path, playbook.replace("CONTENT", json.dumps(expression)), {
        "files/" + name: "inert fixture\n" for name in ("selected.txt", "nested.txt", "other.txt")
    })
    plays, _ = parse_playbook(str(path))
    files = plays[0]["gather_setup_scope"]["controller_lookups"]["file"].get("file", {})
    assert set(files) == captured
    native = _ansible(path, tmp_path)
    assert native[1][3] == "0"
    assert _ansiroll(path, tmp_path) == native


@pytest.mark.skipif(MODERN_TEMPLATING, reason="legacy setup resolves the magic vars lookup")
@pytest.mark.parametrize(("call", "captured"), [
    pytest.param("mapping.values()", {"red.txt", "blue.txt"}, id="values"),
    pytest.param("mapping.items()", {"red.txt", "blue.txt"}, id="items"),
    pytest.param("rows[i].values()", {"red.txt", "blue.txt"}, id="query-values"),
    pytest.param("mapping.copy()", {"red.txt", "blue.txt"}, id="copy"),
    pytest.param("dict(mapping)", {"red.txt", "blue.txt"}, id="dict"),
    pytest.param("mapping.get('red')", {"red.txt"}, id="get"),
    pytest.param("mapping.get('nested').unseen", {"hidden.txt"}, id="get-member"),
    pytest.param("mapping.keys()", set(), id="keys"),
    pytest.param("mapping.values() if false else []", set(), id="unreachable-values"),
])
def test_legacy_setup_captures_file_lookups_from_magic_vars_iteration(tmp_path, call, captured):
    assignment = ("{% set mapping = lookup('vars', 'vars') %}"
                  "{% set rows = query('vars', 'vars') %}{% set i = 0 %}")
    expression = assignment + "{% set unused = " + call + " %}ok"
    playbook = """
- hosts: localhost
  gather_subset: ['!all', '!min', distribution]
  vars:
    red: "{{ lookup('file', 'red.txt') | length }}"
    blue: "{{ lookup('file', 'blue.txt') | length }}"
    nested:
      unseen: "{{ lookup('file', 'hidden.txt') | length }}"
  module_defaults:
    COPY_ACTION:
      content: CONTENT
  tasks: []
""".replace("COPY_ACTION", "copy" if LEGACY_SETUP else "ansible.builtin.copy")
    path = _write(tmp_path, playbook.replace("CONTENT", json.dumps(expression)), {
        "files/" + name: "inert fixture\n" for name in ("red.txt", "blue.txt", "hidden.txt")
    })
    plays, _ = parse_playbook(str(path))
    files = plays[0]["gather_setup_scope"]["controller_lookups"]["file"].get("file", {})
    assert set(files) == captured
    native = _ansible(path, tmp_path)
    assert native[1][3] == "0"
    assert _ansiroll(path, tmp_path) == native


@pytest.mark.skipif(MODERN_TEMPLATING, reason="legacy setup resolves the magic vars lookup")
@pytest.mark.parametrize("expression", [
    "{% for key, value in lookup('vars', 'vars').items() %}"
    "{% if key == 'nested' and value.text | int != 13 %}{{ missing | mandatory }}{% endif %}{% endfor %}ok",
    "{% set values = query('vars', 'vars')[0].values() %}{% for value in values %}"
    "{% set member = value %}{% if member.text is defined and member.text | int != 13 %}"
    "{{ missing | mandatory }}{% endif %}{% endfor %}ok",
    "{% for pair in lookup('vars', 'vars').copy().items() %}"
    "{% if pair[0] == 'nested' and pair[-1].text | int != 13 %}{{ missing | mandatory }}{% endif %}{% endfor %}ok",
])
def test_legacy_setup_captures_projected_nested_file_lookups_from_magic_vars(tmp_path, expression):
    playbook = """
- hosts: localhost
  gather_subset: ['!all', '!min', distribution]
  vars:
    nested:
      text: "{{ lookup('file', 'selected.txt') | length }}"
      unused: "{{ lookup('file', 'unselected.txt') | length }}"
  module_defaults:
    COPY_ACTION:
      content: CONTENT
  tasks: []
""".replace("COPY_ACTION", "copy" if LEGACY_SETUP else "ansible.builtin.copy")
    path = _write(tmp_path, playbook.replace("CONTENT", json.dumps(expression)), {
        "files/" + name: "inert fixture\n" for name in ("selected.txt", "unselected.txt")
    })
    plays, _ = parse_playbook(str(path))
    files = plays[0]["gather_setup_scope"]["controller_lookups"]["file"].get("file", {})
    assert set(files) == {"selected.txt"}
    native = _ansible(path, tmp_path)
    assert native[1][3] == "0"
    assert _ansiroll(path, tmp_path) == native


@pytest.mark.skipif(MODERN_TEMPLATING, reason="legacy setup validates unrelated defaults")
def test_legacy_setup_magic_vars_get_allows_unrelated_deferred_vars_files(tmp_path):
    messages, recap = _assert_parity(tmp_path, """
- hosts: localhost
  gather_subset: ['!all', '!min', distribution]
  vars:
    label: fixture
  vars_files:
    - "settings-{{ 'gathered' if ansible_facts.get('distribution') else 'initial' }}.yml"
  module_defaults:
    COPY_ACTION:
      content: "{{ 'ok' if lookup('vars', 'vars').get('label') == 'fixture' else missing | mandatory }}"
  tasks:
    - debug:
        msg: "{{ other }}"
""".replace("COPY_ACTION", "copy" if LEGACY_SETUP else "ansible.builtin.copy"), {
        "settings-initial.yml": "other: inert",
        "settings-gathered.yml": "other: inert",
    })
    assert messages == ["inert"]
    assert recap[3] == "0"


@pytest.mark.skipif(MODERN_TEMPLATING, reason="legacy setup validates unrelated lookup results")
@pytest.mark.parametrize(("expression", "failure"), [
    ("{{ query('vars', 'absent', 'bad', errors='ignore') | length }}", "1"),
    ("{{ query('vars', 'absent', 'bad', default=none, errors='ignore') | length }}", "1"),
    ("{{ 'ok' if query('vars', 'payload', default='fallback') == ['fallback'] else other_missing }}", "0"),
])
def test_legacy_setup_vars_lookup_stops_at_the_first_undefined_value(tmp_path, expression, failure):
    playbook = """
- hosts: localhost
  gather_subset: ['!all', '!min', distribution]
  vars:
    bad: "{{ lookup('file', 'missing-fixture.txt') }}"
    payload:
      first: "{{ missing }}"
      later: "{{ lookup('file', 'missing-fixture.txt') }}"
  module_defaults:
    COPY_ACTION:
      content: EXPRESSION
  tasks: []
""".replace("COPY_ACTION", "copy" if LEGACY_SETUP else "ansible.builtin.copy")
    path = _write(tmp_path, playbook.replace("EXPRESSION", json.dumps(expression)))
    _, native = _ansible(path, tmp_path)
    _, standalone = _ansiroll(path, tmp_path)
    assert native[3] == failure
    assert standalone == native


@pytest.mark.skipif(MODERN_TEMPLATING or LEGACY_SETUP, reason="legacy setup with validated config options")
def test_legacy_setup_vars_lookup_cannot_suppress_invalid_config_options(tmp_path):
    _, recap = _assert_parity(tmp_path, """
- hosts: localhost
  gather_subset: ['!all', '!min', distribution]
  vars:
    bad_config: "{{ lookup('config', 'DEFAULT_JINJA2_NATIVE', on_missing='bogus') }}"
  module_defaults:
    ansible.builtin.copy:
      content: "{{ query('vars', 'bad_config', errors='ignore') | length }}"
  tasks: []
""")
    assert recap[3] == "1"


@pytest.mark.skipif(MODERN_TEMPLATING, reason="legacy Core eagerly loads setup defaults")
@pytest.mark.parametrize(("expression", "failed"), [
    ('query("ansible.builtin.file", path_name)', False),
    ('lookup("file", missing_name | lower, errors=missing_mode) | default("fallback")', True),
    ('lookup("vars", "alias", errors="ignore")', False),
    ('query("vars", "alias", errors="warn")', False),
    ('query("vars", "mapping_alias", errors="ignore")', False),
    ('query("vars", "list_alias", errors="warn")', False),
    ('query("vars", "list_alias")', True),
    ('''lookup('vars', '{{ lookup("file", "missing-fixture.txt") }}', errors='ignore')''', True),
    ('query("example.custom.vars", "alias", errors="ignore")', True),
    ("vars.alias", False),
])
def test_legacy_setup_respects_file_lookup_scope_and_errors(tmp_path, expression, failed):
    source = "{% set unused = " + expression + " %}synthetic"
    messages, recap = _assert_parity(tmp_path, """
- hosts: localhost
  gather_subset: ['!all', '!min', distribution]
  vars:
    path_name: present-fixture.txt
    missing_name: missing-fixture.txt
    alias: '{{ lookup("file", "missing-fixture.txt") }}'
    mapping_alias:
      member: '{{ lookup("file", "missing-fixture.txt") }}'
    list_alias:
      - '{{ lookup("file", "missing-fixture.txt") }}'
  module_defaults:
    COPY_ACTION:
      content: SETUP_EXPRESSION
  tasks:
    - debug: {msg: gathered}
""".replace("COPY_ACTION", "copy" if LEGACY_SETUP else "ansible.builtin.copy")
       .replace("SETUP_EXPRESSION", json.dumps(source)),
       {"files/present-fixture.txt": "synthetic content\n"})
    assert recap[3] == ("1" if failed else "0")
    assert messages == ([] if failed else ["gathered"])


@pytest.mark.parametrize("plugin", ["example.custom.file", "file"])
def test_implicit_setup_does_not_capture_files_requested_by_custom_lookups(tmp_path, plugin):
    files = {"files/private.txt": "synthetic private contents\n"}
    if plugin == "file":
        files["lookup_plugins/file.py"] = """from ansible.plugins.lookup import LookupBase

class LookupModule(LookupBase):
    def run(self, terms, variables=None, **kwargs):
        return ['ansible_distribution']
"""
    path = _write(tmp_path, """
- hosts: localhost
  module_defaults:
    SETUP_ACTION:
      filter: '{{ lookup("PLUGIN", "private.txt") }}'
  tasks: []
""".replace("SETUP_ACTION", "setup" if LEGACY_SETUP else "ansible.builtin.setup").replace("PLUGIN", plugin), files)
    # Ansible registers playbook-local plugin directories process-wide.
    result = subprocess.run(
        [sys.executable, "-c", "import json, sys; from ansiroll.loader import parse_playbook; "
         "print(json.dumps(parse_playbook(sys.argv[1])[0], default=str))", str(path)],
        env=_env(), cwd=tmp_path, capture_output=True, text=True, timeout=30,
    )
    assert result.returncode == 0, result.stderr
    assert "synthetic private contents" not in result.stdout


@pytest.mark.parametrize("mode", ["success", "ignore", "warn", "strict", "enclosing-ignore", "enclosing-warn"])
def test_setup_replays_a_baked_file_lookup_override(tmp_path, mode):
    enclosing = mode.startswith("enclosing-")
    if enclosing and MODERN_TEMPLATING:
        pytest.skip("legacy setup evaluates enclosing vars lookups eagerly")
    if mode != "success" and not enclosing and not MODERN_TEMPLATING:
        pytest.skip("modern setup lookup error modes")
    expressions = {
        "success": "query('file', 'fixture-lookup.txt') | first",
        "ignore": "'ansible_distribution' if query('file', 'fixture-error.txt', errors='ignore') == [] else missing | mandatory",
        "warn": "'ansible_distribution' if lookup('file', 'fixture-error.txt', errors='warn') is none else missing | mandatory",
        "strict": "'ansible_distribution' if lookup('file', 'fixture-error.txt') is none else 'ansible_hostname'",
    }
    if enclosing:
        expression = ("'ansible_distribution' if query('vars', 'file_alias', errors='%s') == [] "
                      "else missing | mandatory" % mode.split("-", 1)[1])
    else:
        expression = expressions[mode]
    if not LEGACY_SETUP:
        expression = "[" + expression + "]"
    files = {"lookup_plugins/file.py": """
try:
    from ansible.plugins.lookup import LookupBase
except ImportError:
    class LookupBase:
        pass

class LookupModule(LookupBase):
    def run(self, terms, variables=None, **kwargs):
        if terms == ['fixture-error.txt']:
            raise ValueError('synthetic lookup error')
        return ['ansible_distribution']
"""}
    path = _write(tmp_path, """
- hosts: localhost
  gather_subset: ['!all', '!min', distribution]
  vars:
    file_alias: "{{ lookup('file', 'fixture-error.txt') }}"
  module_defaults:
    SETUP_ACTION:
      filter: "{{ EXPRESSION }}"
  tasks:
    - debug: {msg: gathered}
""".replace("SETUP_ACTION", "setup" if LEGACY_SETUP else "ansible.builtin.setup")
        .replace("EXPRESSION", expression), files)
    native = _ansible(path, tmp_path)
    assert native[1][3] == ("1" if mode == "strict" else "0")
    script = tmp_path / "compiled.py"
    build = subprocess.run([sys.executable, "-c", "from pathlib import Path; import sys; "
                            "from ansiroll.compiler import compile_playbook; "
                            "Path(sys.argv[2]).write_text(compile_playbook(sys.argv[1])[0])", str(path), str(script)],
                           cwd=tmp_path, env=_env(), capture_output=True, text=True, timeout=30)
    assert build.returncode == 0, build.stderr
    run = subprocess.run([sys.executable, str(script)], cwd=tmp_path,
                         env=_env(), capture_output=True, text=True, timeout=30)
    assert _summary(run.stdout, run.stderr) == native


@pytest.mark.parametrize(("options", "expected"), [
    ("", " \tpayload"),
    (', lstrip="false"', "payload" if LEGACY_SETUP else " \tpayload"),
    (', rstrip=" OFF "', " \tpayload" if LEGACY_SETUP else " \tpayload \t\n"),
    (', lstrip=" Y ", rstrip="t"', "payload"),
], ids=["defaults", "false-lstrip", "false-rstrip", "true-options"])
def test_implicit_setup_replays_file_lookup_strip_options(tmp_path, options, expected):
    value = f'lookup("file", "strip-check.txt"{options})'
    selected = f'"ansible_distribution" if {value} | length == {len(expected)} else "ansible_hostname"'
    expression = "{{ " + (selected if LEGACY_SETUP else f"[{selected}]") + " }}"
    messages, _ = _assert_parity(tmp_path, """
- hosts: localhost
  gather_facts: true
  module_defaults:
    SETUP_ACTION:
      filter: 'FILTER_EXPRESSION'
  tasks:
    - debug:
        msg: "{{ 'distribution' if ansible_facts.distribution is defined else 'hostname' }}"
""".replace("SETUP_ACTION", "setup" if LEGACY_SETUP else "ansible.builtin.setup")
                  .replace("FILTER_EXPRESSION", expression),
        {"files/strip-check.txt": " \tpayload \t\n"})
    assert messages == ["distribution"]


@pytest.mark.parametrize("source", ["play-vars", "vars-files"])
def test_implicit_setup_replays_file_lookups_reachable_at_launch(tmp_path, source):
    def lookup(filename):
        return f'lookup("file", "{filename}.txt")'

    def expression(value):
        return "{{ " + (value if LEGACY_SETUP else f"[{value}]") + " }}"

    selected = lookup("production")
    dead = lookup("unreachable")
    alternate = f"({dead} if false else {selected})"
    initial = lookup("default")
    files = {
        "files/default.txt": "ansible_hostname\n",
        "files/production.txt": "ansible_distribution\n",
        "files/unreachable.txt": "never capture this file\n",
    }
    if source == "vars-files":
        definitions = "  vars_files: ['config-{{ profile }}.yml']\n"
        files["config-dev.yml"] = "fact_filter: " + json.dumps(expression(initial))
        files["config-prod.yml"] = "fact_filter: " + json.dumps(expression(alternate))
    else:
        definitions = "    fact_filter: " + json.dumps(expression(f"{initial} if profile == 'dev' else {alternate}")) + "\n"
    path = _write(tmp_path, """
- hosts: localhost
  vars:
    profile: dev
DEFINITIONS  module_defaults:
    SETUP_ACTION:
      filter: '{{ fact_filter }}'
  tasks:
    - assert:
        that:
          - ansible_facts.distribution is defined
          - ansible_facts.hostname is undefined
""".replace("SETUP_ACTION", "setup" if LEGACY_SETUP else "ansible.builtin.setup")
                  .replace("DEFINITIONS", definitions), files)
    plays, _ = parse_playbook(str(path))
    captured = plays[0]["gather_setup_scope"]["controller_lookups"]["file"]["file"]
    assert set(captured) == {"default.txt", "production.txt"}
    artifact = tmp_path / "compiled.py"
    artifact.write_text(compile_playbook(str(path))[0])
    result = subprocess.run([sys.executable, str(artifact)], cwd=tmp_path,
                            env={**_env(), "ANSIROLL_EXTRA_VARS": '{"profile":"prod"}'},
                            capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize("member", ["settings.filename", "settings['nested'].filename"])
def test_implicit_setup_captures_static_file_mapping_members(tmp_path, member):
    lookup = 'lookup("file", ' + member + ')'
    filter_value = lookup if LEGACY_SETUP else "[" + lookup + "]"
    path = _write(tmp_path, """
- hosts: localhost
  gather_facts: true
  vars:
    settings:
      filename: fact-filter.txt
      nested: {filename: fact-filter.txt}
      other: omitted.txt
  module_defaults:
    SETUP_ACTION:
      fact_path: FACT_PATH_EXPRESSION
      filter: FILTER_EXPRESSION
  tasks:
    - debug:
        msg: "{{ 'filtered' if ansible_facts.distribution is defined and ansible_facts.hostname is undefined else 'unfiltered' }}"
""".replace("SETUP_ACTION", "setup" if LEGACY_SETUP else "ansible.builtin.setup")
       .replace("FACT_PATH_EXPRESSION", json.dumps("{% set unused = " + lookup + " %}empty-fact-path"))
       .replace("FILTER_EXPRESSION", json.dumps("{{ " + filter_value + " }}")),
        {"files/fact-filter.txt": "ansible_distribution\n", "files/omitted.txt": "unused fixture\n"})
    plays, _ = parse_playbook(str(path))
    captured = plays[0]["gather_setup_scope"]["controller_lookups"]["file"]["file"]
    assert captured == {"fact-filter.txt": "ansible_distribution\n"}
    native = _ansible(path, tmp_path)
    assert native[0] == ["filtered"]
    assert _ansiroll(path, tmp_path) == native


@pytest.mark.parametrize("member", ["settings.filename", "settings.items", "settings[dynamic_key]"])
def test_implicit_setup_only_captures_available_static_file_mapping_members(tmp_path, member):
    project = tmp_path / "project"
    project.mkdir()
    sibling = tmp_path / "outside.txt"
    sibling.write_text("outside fixture\n")
    (project / "linked.txt").symlink_to(sibling)
    expression = "lookup('file', " + member + ", errors='ignore')"
    if not LEGACY_SETUP:
        expression = "[" + expression + "]"
    path = _write(project, """
- hosts: localhost
  gather_facts: true
  vars:
    settings:
      filename: linked.txt
      items: local.txt
    dynamic_key: items
  module_defaults:
    SETUP_ACTION:
      filter: FILTER_EXPRESSION
  tasks: []
""".replace("SETUP_ACTION", "setup" if LEGACY_SETUP else "ansible.builtin.setup")
       .replace("FILTER_EXPRESSION", json.dumps("{{ " + expression + " }}")),
        {"files/local.txt": "fixture not selected by a static member\n"})
    plays, _ = parse_playbook(str(path))
    lookups = plays[0]["gather_setup_scope"]["controller_lookups"]
    assert not lookups["file"].get("file")
    assert not lookups["file_errors"].get("file")
    if member == "settings.filename":
        result = _ansiroll(path, project, raw=True)
        assert result.returncode != 0
        assert "setup requires an uncaptured controller file 'linked.txt'" in result.stdout


@pytest.mark.skipif(MODERN_TEMPLATING, reason="legacy setup evaluates unrelated action defaults")
@pytest.mark.parametrize(("term", "filename_var"), [
    ("path_name", "path_name: %s\n"),
    ("settings.filename", "settings: {filename: %s}\n"),
])
def test_legacy_setup_captures_plain_alternate_filename(tmp_path, term, filename_var):
    path = _write(tmp_path, """
- hosts: localhost
  vars:
    profile: dev
  vars_files: ['config-{{ profile }}.yml']
  module_defaults:
    COPY_ACTION:
      content: '{% set unused = query("file", FILE_TERM) %}fixture'
  tasks:
    - debug: {msg: gathered}
""".replace("COPY_ACTION", "copy" if LEGACY_SETUP else "ansible.builtin.copy").replace("FILE_TERM", term), {
        "config-dev.yml": filename_var % "build.txt",
        "config-prod.yml": filename_var % "launch.txt",
        "files/build.txt": "build fixture\n",
        "files/launch.txt": "launch fixture\n",
    })
    plays, _ = parse_playbook(str(path))
    captured = plays[0]["gather_setup_scope"]["controller_lookups"]["file"]["file"]
    assert set(captured) == {"build.txt", "launch.txt"}
    artifact = tmp_path / "compiled.py"
    artifact.write_text(compile_playbook(str(path))[0])
    result = subprocess.run([sys.executable, str(artifact)], cwd=tmp_path,
                            env={**_env(), "ANSIROLL_EXTRA_VARS": '{"profile":"prod"}'},
                            capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.skipif(MODERN_TEMPLATING, reason="legacy setup captures file lookups from defaults")
def test_legacy_setup_keeps_alternate_members_merged_with_extra_vars(tmp_path, monkeypatch):
    monkeypatch.setattr(C, "DEFAULT_HASH_BEHAVIOUR", "merge")
    path = _write(tmp_path, """
- hosts: localhost
  vars:
    profile: dev
  vars_files: ['config-{{ profile }}.yml']
  module_defaults:
    COPY_ACTION:
      content: '{{ settings.content }}'
  tasks: []
""".replace("COPY_ACTION", "copy" if LEGACY_SETUP else "ansible.builtin.copy"), {
        "config-dev.yml": "settings: {content: build}\n",
        "config-prod.yml": """settings: {content: '{{ lookup("file", "launch.txt") }}'}\n""",
        "files/launch.txt": "launch fixture\n",
    })
    plays, _ = parse_playbook(str(path), extra_vars={"settings": {"extra": True}})
    captured = plays[0]["gather_setup_scope"]["controller_lookups"]["file"]["file"]
    assert set(captured) == {"launch.txt"}


@pytest.mark.skipif(MODERN_TEMPLATING, reason="legacy setup can resolve a bare file-lookup term")
def test_legacy_setup_confines_compile_selected_filename_binding(tmp_path):
    sibling = tmp_path / "controller-fixture.txt"
    sibling.write_text("fixture outside lookup roots\n")
    project = tmp_path / "playbook"
    project.mkdir()
    path = _write(project, """
- hosts: localhost
  module_defaults:
    COPY_ACTION:
      content: '{{ query("file", selected_name) }}'
  tasks: []
""".replace("COPY_ACTION", "copy" if LEGACY_SETUP else "ansible.builtin.copy"))
    plays, _ = parse_playbook(str(path), extra_vars={"selected_name": str(sibling)})
    captured = plays[0]["gather_setup_scope"]["controller_lookups"]["file"]
    assert str(sibling) not in captured.get("file", {})


@pytest.mark.parametrize("merge", [False, True], ids=["replace", "merge"])
def test_implicit_setup_does_not_capture_shadowed_vars_file_lookups(tmp_path, monkeypatch, merge):
    monkeypatch.setattr(C, "DEFAULT_HASH_BEHAVIOUR", "merge" if merge else "replace")
    path = _write(tmp_path, """
- hosts: localhost
  vars_files: ['optional-{{ profile }}.yml', earlier.yml, final.yml]
  module_defaults:
    SETUP_ACTION:
      filter: '{{ settings.fact_filter }}'
  tasks: []
""".replace("SETUP_ACTION", "setup" if LEGACY_SETUP else "ansible.builtin.setup"), {
        "optional-production.yml": "settings: {other: present}\n",
        "earlier.yml": "settings: {fact_filter: '{{ lookup(\"file\", \"unselected.txt\") }}'}\n",
        "final.yml": "settings: {fact_filter: '{{ lookup(\"file\", \"selected.txt\") }}'}\n",
        "files/unselected.txt": "uncaptured fixture contents\n",
        "files/selected.txt": "ansible_distribution\n",
    })
    plays, _ = parse_playbook(str(path))
    captured = plays[0]["gather_setup_scope"]["controller_lookups"]["file"]["file"]
    assert set(captured) == {"selected.txt"}


@pytest.mark.parametrize("use_strategy", [False, True], ids=["standalone", "strategy"])
def test_implicit_setup_skips_an_undefined_environment_value(tmp_path, use_strategy):
    path = _write(tmp_path, """
- hosts: localhost
  gather_facts: true
  fact_path: "{{ playbook_dir }}/facts"
  gather_subset: ['!all', '!min', local]
  environment:
    ANSIROLL_GATHER_PROBE: "{{ unavailable_during_setup }}"
  tasks: []
""", {"facts/probe.fact": '{"value":"setup"}\n'})
    _, recap = (_ansible(path, tmp_path, strategy="ansiroll.core.ansiroll")
                if use_strategy else _ansiroll(path, tmp_path))
    assert recap[0] == "1"
    assert recap[3] == "0"


@pytest.mark.skipif(not MODERN_TEMPLATING, reason="legacy setup evaluates path defaults differently")
@pytest.mark.parametrize("use_strategy", [False, True], ids=["standalone", "strategy"])
def test_implicit_setup_uses_default_fact_path_when_explicit_value_is_null(tmp_path, use_strategy):
    messages, _ = _assert_parity(tmp_path, """
- hosts: localhost
  gather_facts: true
  gather_subset: ['!all', '!min', local]
  fact_path: "{{ none }}"
  module_defaults:
    ansible.builtin.setup:
      fact_path: "{{ playbook_dir }}/facts"
  tasks:
    - debug: {msg: "{{ ansible_local.probe.value }}"}
""", {"facts/probe.fact": '{"value":"default path"}\n'}, use_strategy=use_strategy)
    assert messages == ["default path"]


@pytest.mark.parametrize("use_strategy", [False, True], ids=["standalone", "strategy"])
def test_implicit_setup_resolves_options_in_their_native_scope(tmp_path, use_strategy):
    messages, _ = _assert_parity(tmp_path, """
- hosts: localhost
  gather_facts: false
  tasks:
    - set_fact:
        subsets: [all]
        directory: "{{ playbook_dir }}/facts"
- hosts: localhost
  gather_facts: true
  vars:
    subsets: ['!all', '!min', local]
    directory: "{{ playbook_dir }}/unselected"
  gather_subset: "{{ subsets }}"
  fact_path: "{{ PATH_EXPRESSION if ansible_facts is defined and ansible_facts == {} else omit }}"
  tasks:
    - debug:
        msg: "{{ ansible_local.probe.value }}/{{ 'full' if ansible_facts.distribution is defined else 'subset' }}"
""".replace("PATH_EXPRESSION", "vars.directory" if MODERN_TEMPLATING else "directory"),
                                 {"facts/probe.fact": '{"value":"early"}\n'}, use_strategy=use_strategy)
    assert messages == ["early/subset"]


@pytest.mark.parametrize("use_strategy", [False, True], ids=["standalone", "strategy"])
def test_implicit_setup_exposes_task_search_path(tmp_path, use_strategy):
    messages, _ = _assert_parity(tmp_path, """
- hosts: localhost
  gather_facts: true
  gather_subset: ['!all', '!min', local]
  fact_path: "{{ ansible_search_path[0] }}/facts"
  tasks:
    - debug: {msg: "{{ ansible_local.probe.value }}"}
""", {"facts/probe.fact": '{"value":"search-path"}\n'}, use_strategy=use_strategy)
    assert messages == ["search-path"]


@pytest.mark.parametrize("use_strategy", [False, True], ids=["standalone", "strategy"])
def test_implicit_setup_reads_public_role_fact_path(tmp_path, use_strategy):
    messages, _ = _assert_parity(tmp_path, """
- hosts: localhost
  gather_facts: true
  gather_subset: ['!all', '!min', local]
  fact_path: "{{ directory }}"
  roles: [profile]
  tasks:
    - debug: {msg: "{{ ansible_local.probe.value }}"}
""", {
        "roles/profile/defaults/main.yml": 'directory: "{{ playbook_dir }}/facts"\n',
        "roles/profile/tasks/main.yml": "[]\n",
        "facts/probe.fact": '{"value":"role-default"}\n',
    }, use_strategy=use_strategy)
    assert messages == ["role-default"]


@pytest.mark.skipif(not MODERN_TEMPLATING, reason="older cores keep omit placeholders in lists")
@pytest.mark.parametrize("use_strategy", [False, True], ids=["standalone", "strategy"])
def test_implicit_setup_drops_omitted_subset_entries(tmp_path, use_strategy):
    messages, _ = _assert_parity(tmp_path, """
- hosts: localhost
  gather_facts: true
  gather_subset: ['!all', '!min', local, "{{ optional_subset | default(omit) }}"]
  fact_path: "{{ playbook_dir }}/facts"
  tasks:
    - debug: {msg: "{{ ansible_local.probe.value }}"}
""", {"facts/probe.fact": '{"value":"omit"}\n'}, use_strategy=use_strategy)
    assert messages == ["omit"]


def test_strategy_resolves_implicit_fact_path_lookup_on_controller(tmp_path):
    messages, _ = _assert_parity(tmp_path, """
- hosts: localhost
  gather_facts: true
  gather_subset: ['!all', '!min', local]
  fact_path: '{{ lookup("file", "fact-directory.txt") }}'
  tasks:
    - debug: {msg: "{{ ansible_local.probe.value }}"}
""", {
        "files/fact-directory.txt": str(tmp_path / "facts") + "\n",
        "facts/probe.fact": '{"value":"controller"}\n',
    }, use_strategy=True)
    assert messages == ["controller"]


def test_standalone_implicit_fact_path_uses_vars_file_selected_by_cached_facts(tmp_path):
    messages, _ = _assert_parity(tmp_path, """
- hosts: localhost
  gather_facts: true
  gather_subset: ['!all', '!min', distribution]
  tasks: []
- hosts: localhost
  gather_facts: true
  gather_subset: ['!all', '!min', local]
  vars_files: ["vars-{{ 'cached' if ansible_facts.os_family is defined else 'before' }}.yml"]
  fact_path: "{{ directory }}"
  tasks:
    - debug: {msg: "{{ ansible_local.probe.value }}"}
""", {
        "vars-cached.yml": 'directory: "{{ playbook_dir }}/facts"\n',
        "vars-before.yml": 'directory: "{{ playbook_dir }}/missing"\n',
        "facts/probe.fact": '{"value":"cached"}\n',
    })
    assert messages == ["cached"]


@pytest.mark.parametrize("use_strategy", [False, True], ids=["standalone", "strategy"])
def test_block_aliases_follow_child_task_precedence(tmp_path, use_strategy):
    messages, _ = _assert_parity(tmp_path, """
- hosts: localhost
  gather_facts: false
  tasks:
    - set_fact: {value: first}
    - block:
        - debug:
            msg: "{{ value }} / {{ alias }} / {{ nested.leaf }}"
        - set_fact: {value: second}
        - debug:
            msg: "{{ value }} / {{ alias }} / {{ nested.leaf }}"
        - debug:
            msg: "{{ other }} / {{ other_alias }}"
          vars:
            other: task
      vars:
        value: block
        alias: "{{ value }}"
        nested: {leaf: "{{ value }}"}
        other: block
        other_alias: "{{ other }}"
""", use_strategy=use_strategy)
    assert messages == ["first / first / first", "second / second / second", "task / task"]


@pytest.mark.skipif(Version(__version__) < Version("2.20"), reason="modern task vars snapshot behavior")
@pytest.mark.parametrize("use_strategy", [False, True], ids=["standalone", "strategy"])
def test_block_aliases_preserve_the_preexecution_vars_snapshot(tmp_path, use_strategy):
    messages, _ = _assert_parity(tmp_path, """
- hosts: localhost
  gather_facts: false
  tasks:
    - block:
        - debug:
            msg: "{{ item }} / {{ from_snapshot }}"
          loop: [current]
        - debug:
            msg: register-snapshot
          register: out
          failed_when: saw_register
      vars:
        from_snapshot: "{{ vars.item | default('snapshot') }}"
        saw_register: "{{ vars.out is defined }}"
""", use_strategy=use_strategy)
    assert messages == ["current / snapshot", "register-snapshot"]


@pytest.mark.skipif(Version(__version__) < Version("2.20"), reason="modern templating cache behavior")
@pytest.mark.parametrize("use_strategy", [False, True], ids=["standalone", "strategy"])
def test_block_aliases_and_containers_are_reused_in_a_render(tmp_path, use_strategy):
    messages, _ = _assert_parity(tmp_path, """
- hosts: localhost
  gather_facts: false
  tasks:
    - block:
        - debug:
            msg: "{% for i in range(2) %}{% set unused = entries.append(i) if loop.first else none %}{{ entries | length }}{% endfor %}"
        - debug:
            msg: "{% set first = timestamp %}{% for i in range(2) %}{{ first == timestamp }}{% endfor %}"
        - debug:
            msg: "{% set first = details.timestamp %}cached={{ first == details.timestamp }}"
      vars:
        entries: []
        timestamp: "{{ now() }}"
        details: {timestamp: "{{ now() }}"}
""", use_strategy=use_strategy)
    assert messages == ["11", "TrueTrue", "cached=True"]


@pytest.mark.skipif(MODERN_TEMPLATING, reason="legacy vars iteration exposes raw template text")
def test_block_alias_source_is_preserved_during_legacy_vars_iteration(tmp_path, monkeypatch):
    monkeypatch.setenv("ANSIBLE_JINJA2_NATIVE", "False")
    messages, _ = _assert_parity(tmp_path, """
- hosts: localhost
  gather_facts: false
  tasks:
    - block:
        - debug: {msg: "{{ alias }} / {{ observed }}"}
          vars:
            observed: "{% for key, value in vars.items() if key == 'alias' %}{{ value }}{% endfor %}"
      vars:
        x: value
        alias: "prefix={{ x }}"
""")
    assert messages == ["prefix=value / prefix={{ x }}"]


@pytest.mark.skipif(MODERN_TEMPLATING, reason="legacy magic vars exposes play template sources")
@pytest.mark.parametrize("native", ["False", "True"])
def test_loop_magic_vars_preserves_the_legacy_play_alias_source(tmp_path, monkeypatch, native):
    monkeypatch.setenv("ANSIBLE_JINJA2_NATIVE", native)
    messages, _ = _assert_parity(tmp_path, """
- hosts: localhost
  gather_facts: false
  vars: {play_alias: "{{ 'play' }}"}
  tasks:
    - debug: {msg: "{{ vars.play_alias }} / {{ play_alias }} / {{ item }}"}
      vars: {vars: {custom: x}}
      loop: [alpha, beta]
""")
    assert messages == ["{{ 'play' }} / play / alpha", "{{ 'play' }} / play / beta"]


@pytest.mark.parametrize("native", ["False", "True"])
def test_non_loop_magic_vars_preserves_the_play_alias_source_on_legacy_core(tmp_path, monkeypatch, native):
    monkeypatch.setenv("ANSIBLE_JINJA2_NATIVE", native)
    messages, recap = _assert_parity(tmp_path, """
- hosts: localhost
  gather_facts: false
  vars: {play_alias: "{{ 'play' }}"}
  tasks:
    - debug: {msg: "value={{ vars.play_alias }}"}
    - debug: {msg: "{{ 'equal' if vars.play_alias == 'play' else 'different' }}"}
""")
    assert messages == (["value=play", "equal"] if MODERN_TEMPLATING else ["value={{ 'play' }}", "different"])
    assert recap[:4] == ("2", "0", "0", "0")


def test_reference_bootstrap_ignores_tests_module_in_playbook_directory(tmp_path):
    (tmp_path / "tests.py").write_text("raise RuntimeError('unexpected playbook-local import')\n")
    result = subprocess.run(
        ansible_playbook_command() + ["--version"], cwd=tmp_path, env=_env(),
        capture_output=True, text=True, timeout=30, check=True,
    )
    assert __version__ in result.stdout


@pytest.mark.parametrize("shadow_path", ["playbook", "symlink", "inherited"])
def test_reference_bootstrap_uses_stdlib_runpy(tmp_path, monkeypatch, shadow_path):
    playbook_dir = tmp_path / "playbook"
    playbook_dir.mkdir()
    shadow_dir = tmp_path / "dependencies" if shadow_path == "inherited" else playbook_dir
    shadow_dir.mkdir(exist_ok=True)
    (shadow_dir / "runpy.py").write_text("raise RuntimeError('unexpected runpy from PYTHONPATH')\n")
    import_path = shadow_dir
    if shadow_path == "symlink":
        import_path = tmp_path / "playbook-link"
        try:
            import_path.symlink_to(playbook_dir, target_is_directory=True)
        except (OSError, NotImplementedError) as exc:
            pytest.skip(f"directory symlinks unavailable: {exc}")
    monkeypatch.setenv("PYTHONPATH", str(import_path), prepend=os.pathsep)
    command = ansible_playbook_command()
    if sys.version_info >= (3, 11):
        command[1:1] = ["-X", "frozen_modules=off"]
    result = subprocess.run(
        command + ["--version"], cwd=playbook_dir, env=_env(),
        capture_output=True, text=True, timeout=30, check=True,
    )
    assert __version__ in result.stdout


@pytest.mark.parametrize("module", ["csv", "_csv"])
def test_reference_launcher_discovery_uses_stdlib_csv(tmp_path, monkeypatch, module):
    from tests import _reference_python

    (tmp_path / f"{module}.py").write_text("raise RuntimeError('unexpected playbook-local CSV module')\n")
    monkeypatch.setenv("PYTHONPATH", str(tmp_path), prepend=os.pathsep)
    command = _reference_python(
        "script, _, _ = _parity_bootstrap['_select_playbook_launcher'](sys.argv.pop(1), sys.argv.pop(1)); "
        "print(script)",
        discover=True,
    )
    result = subprocess.run(
        command + [__version__], cwd=tmp_path, env=_env(),
        capture_output=True, text=True, timeout=30,
    )
    assert result.returncode == 0, result.stderr
    assert not result.stdout.strip() or os.path.isfile(result.stdout.strip())


def test_reference_launcher_ignores_archived_distribution_metadata(tmp_path, monkeypatch):
    from zipfile import ZipFile

    archive = tmp_path / "foreign.zip"
    with ZipFile(archive, "w") as zipped:
        zipped.writestr("ansible_core-0.0.dist-info/METADATA", "Name: ansible-core\nVersion: 0.0\n")
    monkeypatch.setenv("PYTHONPATH", str(archive), prepend=os.pathsep)
    result = subprocess.run(
        ansible_playbook_command() + ["--version"], cwd=tmp_path, env=_env(),
        capture_output=True, text=True, timeout=30, check=True,
    )
    assert __version__ in result.stdout


def test_reference_bootstrap_preserves_playbook_local_imports(tmp_path, monkeypatch):
    from tests import _reference_python

    monkeypatch.delenv("PYTHONPATH", raising=False)
    (tmp_path / "tests.py").write_text("raise RuntimeError('unexpected playbook-local tests module')\n")
    (tmp_path / "parity_playbook_helper.py").write_text("SOURCE = 'playbook'\n")
    command = _reference_python(
        "_parity_bootstrap['_load_reference_ansible'](sys.argv.pop(1)); "
        "from parity_playbook_helper import SOURCE; print(SOURCE)"
    )
    result = subprocess.run(
        command, cwd=tmp_path, env=_env(), capture_output=True, text=True, timeout=10, check=True,
    )
    assert result.stdout.strip() == "playbook"


def test_reference_bootstrap_rejects_a_cached_foreign_ansible_submodule(tmp_path):
    expected = tmp_path / "expected" / "ansible" / "__init__.py"
    foreign = tmp_path / "foreign" / "ansible" / "release.py"
    command = (
        "import sys, types; from tests import _load_reference_ansible; "
        "module = types.ModuleType('ansible.release'); module.__file__ = sys.argv[2]; "
        "sys.modules[module.__name__] = module; _load_reference_ansible(sys.argv[1])"
    )
    result = subprocess.run(
        [sys.executable, "-c", command, str(expected), str(foreign)],
        cwd=tmp_path, env=_env(), capture_output=True, text=True, timeout=10,
    )
    assert result.returncode != 0
    assert "cached ansible.release" in result.stderr
    assert str(foreign) in result.stderr and str(expected.parent) in result.stderr


@pytest.mark.parametrize("alias, external", [
    ("ansible.compat.selectors", "selectors"),
    ("ansible.module_utils.compat.selectors", "selectors"),
    ("ansible.module_utils.distro", "distro"),
])
def test_reference_bootstrap_accepts_ansible_compatibility_aliases(tmp_path, alias, external):
    import ansible

    command = (
        "import selectors, sys, types; from tests import _load_reference_ansible; "
        "_load_reference_ansible(sys.argv[1]); "
        "module = sys.modules.get(sys.argv[3]) or types.ModuleType(sys.argv[3]); "
        "module.__file__ = getattr(module, '__file__', selectors.__file__); "
        "sys.modules[sys.argv[2]] = sys.modules[sys.argv[3]] = module; "
        "_load_reference_ansible(sys.argv[1])"
    )
    subprocess.run(
        [sys.executable, "-c", command, os.path.abspath(ansible.__file__), alias, external],
        cwd=tmp_path, env=_env(),
        capture_output=True, text=True, timeout=10, check=True,
    )


@pytest.mark.parametrize("replace_alias", [False, True])
def test_reference_bootstrap_verifies_six_alias_identity(tmp_path, replace_alias):
    import ansible
    from pathlib import Path

    if not Path(ansible.__file__).with_name("module_utils").joinpath("six", "__init__.py").is_file():
        pytest.skip("Ansible does not ship vendored six")
    alias = "ansible.module_utils.six.moves.http_cookiejar"
    command = (
        "import http.cookiejar, importlib, sys, types; from tests import _load_reference_ansible; "
        "_load_reference_ansible(sys.argv[1]); "
        "module = importlib.import_module(sys.argv[2]); assert module is http.cookiejar; "
        "foreign = types.ModuleType(sys.argv[2]); foreign.__file__ = module.__file__; "
        "sys.modules[sys.argv[2]] = foreign if sys.argv[3] == 'replace' else module; "
        "_load_reference_ansible(sys.argv[1])"
    )
    result = subprocess.run(
        [sys.executable, "-c", command, os.path.abspath(ansible.__file__), alias,
         "replace" if replace_alias else "keep"],
        cwd=tmp_path, env=_env(), capture_output=True, text=True, timeout=10,
    )
    if replace_alias:
        assert result.returncode != 0
        assert f"cached {alias} came from" in result.stderr
    else:
        assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("version", ["2.12.10", "2.14.18"])
def test_reference_playbook_selects_the_matching_installed_launcher_lazily(tmp_path, monkeypatch, version):
    from importlib import metadata
    from pathlib import Path
    from types import ModuleType, SimpleNamespace

    import tests

    launcher = Path("bin/ansible-playbook")
    (tmp_path / launcher).parent.mkdir()
    (tmp_path / launcher).write_text("#!/usr/bin/env python3\nfrom ansible.cli.playbook import main\nmain()\n")
    ansible_package = str(tmp_path / "ansible")

    def distributions(name, path):
        assert name == "ansible-core"
        assert str(tmp_path) in path
        # Its records must not be accessed, because it is a different install.
        yield SimpleNamespace(locate_file=lambda entry: tmp_path / "foreign" / entry)
        yield SimpleNamespace(files=[launcher], locate_file=lambda entry: tmp_path / entry)
        pytest.fail("searched later distributions after selecting the pinned launcher")

    def verify_legacy(script, package, diagnostics, associated):
        assert package == ansible_package and associated
        return script, (), True

    seen = []
    cli = ModuleType("ansible.cli")
    cli.playbook = SimpleNamespace(main=lambda: seen.extend(sys.argv))
    monkeypatch.setattr(tests, "_load_reference_ansible", lambda filename: ansible_package)
    monkeypatch.setattr(tests, "_legacy_python_launcher", verify_legacy)
    monkeypatch.setattr(tests, "_run_legacy_playbook", lambda filename, script: seen.extend([script, *sys.argv[1:]]))
    monkeypatch.setattr(metadata, "distributions", distributions)
    monkeypatch.setitem(sys.modules, "ansible.cli", cli)
    monkeypatch.setattr(sys, "argv", ["-c", "--version"])
    monkeypatch.setattr(sys, "path", sys.path[:])
    monkeypatch.setenv("PATH", "")
    filename = str(tmp_path / "ansible" / "__init__.py")
    script, flags, legacy = tests._select_playbook_launcher(filename, version)
    assert not flags
    runner = tests._run_legacy_playbook if legacy else tests._run_modern_playbook
    runner(filename, script)
    assert seen == [str(tmp_path / launcher), "--version"]


@pytest.mark.parametrize("match_location", [None, "path", "sibling", "wrong-python"])
def test_modern_launcher_verifies_fallback_installations(tmp_path, monkeypatch, match_location):
    from types import ModuleType, SimpleNamespace

    import tests

    package_dir = tmp_path / "matching" / "lib" / "python3" / "dist-packages" / "ansible"
    package_dir.mkdir(parents=True)
    package = str(package_dir)
    foreign = str(tmp_path / "foreign" / "bin" / "ansible-playbook")
    matching = str(tmp_path / "matching" / "bin" / "ansible-playbook")
    wrapper = str(tmp_path / "matching" / "bin" / "custom-ansible-playbook")
    sibling = matching if match_location == "sibling" else foreign
    selected_python = os.path.join(os.path.dirname(sibling), "python")
    seen = []
    for path in (foreign, matching, wrapper):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        interpreter = "/other/bin/python3 -P" if path == matching and match_location == "wrong-python" else selected_python
        source = f"#!{interpreter}\nfrom ansible.cli.playbook import main\nmain()\n"
        if path == wrapper:
            source = source.replace("main()\n", "import os\nos.environ['ANSIBLE_CONFIG'] = '/other.cfg'\nmain()\n")
        with open(path, "w") as script:
            script.write(source)

    cli = ModuleType("ansible.cli")
    cli.playbook = SimpleNamespace(main=lambda: seen.append(sys.argv[0]))
    monkeypatch.setattr(sys, "executable", selected_python)
    monkeypatch.setitem(sys.modules, "ansible.cli", cli)
    monkeypatch.setattr(sys, "argv", ["-c", "--version"])
    monkeypatch.setattr(sys, "path", sys.path[:])
    monkeypatch.setattr(tests, "_installed_playbook_launchers", lambda package: iter(()))
    path = [wrapper, foreign, matching] if match_location in ("path", "wrong-python") else [wrapper, foreign]
    monkeypatch.setattr(tests, "_path_playbook_launchers", lambda: iter(path))
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: pytest.fail("launcher was probed"))
    monkeypatch.setattr(tests, "_load_reference_ansible", lambda filename: package)
    monkeypatch.setenv("PYTHONPATH", str(tmp_path))
    filename = os.path.join(package, "__init__.py")
    script, flags, legacy = tests._select_playbook_launcher(filename, "2.14.18")
    assert not flags and not legacy
    tests._run_modern_playbook(filename, script)
    if match_location in ("path", "sibling"):
        assert seen == [matching]
    else:
        assert seen == [os.path.join(package, "cli", "playbook.py")]
        assert os.path.dirname(foreign) not in sys.path


@pytest.mark.parametrize("venv", [False, True])
def test_fallback_installation_uses_the_candidate_scheme_and_abi(tmp_path, monkeypatch, venv):
    import sysconfig

    from tests import _launcher_installation_matches

    package = tmp_path / "lib" / "python3.14t" / "site-packages" / "ansible"
    package.mkdir(parents=True)
    if venv:
        (tmp_path / "pyvenv.cfg").touch()

    def install_path(kind, vars, **kwargs):
        assert kind in ("purelib", "platlib")
        assert vars == {"base": str(tmp_path), "platbase": str(tmp_path)}
        assert kwargs == ({"scheme": "venv"} if venv else {})
        return str(package.parent)

    monkeypatch.setattr(sysconfig, "get_scheme_names", lambda: ("posix_local", "venv"))
    monkeypatch.setattr(sysconfig, "get_path", install_path)
    assert _launcher_installation_matches(tmp_path / "bin" / "ansible-playbook", str(package))


@pytest.mark.parametrize("config_beside_python", [False, True])
def test_fallback_distinguishes_venvs_that_share_the_python_binary(tmp_path, monkeypatch, config_beside_python):
    from tests import _stock_playbook_flags

    system = tmp_path / "system" / "bin" / "python3"
    system.parent.mkdir(parents=True)
    system.touch()
    executables = []
    for name in ("selected", "foreign"):
        root = tmp_path / ("shared" if config_beside_python else name)
        bin_dir = f"{name}-bin" if config_beside_python else "bin"
        executable = root / bin_dir / "python3"
        executable.parent.mkdir(parents=True)
        config_dir = executable.parent if config_beside_python else root
        (config_dir / "pyvenv.cfg").touch()
        try:
            executable.symlink_to(system)
        except (OSError, NotImplementedError) as exc:
            pytest.skip(f"symlinks unavailable: {exc}")
        executables.append(executable)
    selected, foreign = executables
    monkeypatch.setattr(sys, "executable", str(selected))
    script = selected.with_name("ansible-playbook")
    body = "from ansible.cli.playbook import main\nmain()\n"
    script.write_text(f"#!{foreign} -s\n{body}")
    assert _stock_playbook_flags(script, str(tmp_path), match_python=True) is None
    script.write_text(f"#!{selected} -s\n{body}")
    assert _stock_playbook_flags(script, str(tmp_path), match_python=True) == ("-s",)
    alias = tmp_path / "alias" / "bin"
    alias.parent.mkdir()
    alias.symlink_to(selected.parent, target_is_directory=True)
    script.write_text(f"#!{alias / 'python3'} -s\n{body}")
    assert _stock_playbook_flags(script, str(tmp_path), match_python=True) is None


@pytest.mark.parametrize("has_matching_python", [False, True])
def test_legacy_launcher_prefers_matching_python_and_ignores_foreign_flags(tmp_path, monkeypatch, has_matching_python):
    import tests

    package = tmp_path / "ansible"
    stub = package / "cli" / "scripts" / "ansible_cli_stub.py"
    stub.parent.mkdir(parents=True)
    body = "start_expected_release()\n"
    stub.write_text(f"#!/usr/bin/env python\n{body}")
    selected = tmp_path / "selected" / "python3"
    monkeypatch.setattr(sys, "executable", str(selected))
    launches = []
    for name, interpreter in [("foreign-flags", "/other/bin/python3 -s"),
                              ("foreign-plain", "/other/bin/python3"), ("matching", selected)]:
        script = tmp_path / name / "ansible-playbook"
        script.parent.mkdir()
        script.write_text(f"#!{interpreter}\n{body}")
        launches.append(str(script))
    monkeypatch.setattr(tests, "_installed_playbook_launchers", lambda package: iter(()))
    candidates = launches if has_matching_python else launches[:2]
    monkeypatch.setattr(tests, "_path_playbook_launchers", lambda: iter(candidates))
    expected = launches[2] if has_matching_python else launches[1]
    assert tests._select_playbook_launcher(str(package / "__init__.py"), "2.12.10") == (expected, (), True)


def test_modern_launcher_accepts_pip_entrypoint(tmp_path):
    from tests import _stock_playbook_flags

    script = tmp_path / "ansible-playbook"
    script.write_text(
        "#!/usr/bin/python3\nimport sys\nfrom ansible.cli.playbook import main\n"
        "if __name__ == '__main__':\n"
        "    sys.argv[0] = sys.argv[0].removesuffix('.exe')\n"
        "    sys.exit(main())\n"
    )
    assert _stock_playbook_flags(str(script), str(tmp_path / "ansible")) == ()


@pytest.mark.parametrize("customized", [False, True])
def test_modern_launcher_recognizes_the_pinned_source_module(tmp_path, customized):
    from tests import _stock_playbook_flags

    package = tmp_path / "ansible"
    module = package / "cli" / "playbook.py"
    module.parent.mkdir(parents=True)
    source = "#!/usr/bin/env python3\ndef main():\n    pass\nif __name__ == '__main__':\n    main()\n"
    module.write_text(source)
    script = tmp_path / "ansible-playbook"
    script.write_text(source + ("set_custom_config()\n" if customized else ""))
    assert _stock_playbook_flags(str(script), str(package)) == (None if customized else ())


def test_modern_launcher_rejects_recorded_wrapper_initialization(tmp_path, monkeypatch):
    import tests

    wrapper = tmp_path / "ansible-playbook"
    wrapper.write_text("#!/usr/bin/env python3\nimport os\nos.environ['ANSIBLE_CONFIG'] = '/other.cfg'\n")
    monkeypatch.setattr(tests, "_installed_playbook_launchers", lambda package: iter([str(wrapper)]))
    with pytest.raises(RuntimeError, match="launcher initialization cannot be replayed"):
        tests._select_playbook_launcher(str(tmp_path / "ansible" / "__init__.py"), "2.14.18")


@pytest.mark.parametrize("version", ["2.12.10", "2.14.18"])
def test_recorded_launcher_does_not_transfer_flags_from_foreign_python(tmp_path, monkeypatch, version):
    import tests

    launcher = tmp_path / "ansible-playbook"
    launcher.write_text("#!/other/bin/python3 -s\nfrom ansible.cli.playbook import main\nmain()\n")
    monkeypatch.setattr(tests, "_installed_playbook_launchers", lambda package: iter([str(launcher)]))
    monkeypatch.setattr(tests, "_path_playbook_launchers", lambda: iter(()))
    monkeypatch.setattr(sys, "executable", str(tmp_path / "selected" / "python3"))
    filename = str(tmp_path / "ansible" / "__init__.py")
    if version == "2.12.10":
        with pytest.raises(FileNotFoundError, match="cannot replay flags from a different Python interpreter"):
            tests._select_playbook_launcher(filename, version)
    else:
        assert tests._select_playbook_launcher(filename, version) == ("", (), False)


@pytest.mark.parametrize("version", ["2.12.10", "2.14.18"])
@pytest.mark.parametrize("no_user_site", [False, True])
@pytest.mark.parametrize("safe_path", [None, "environment", "shebang", "env-shebang"])
def test_launcher_import_order_matches_safe_path(tmp_path, monkeypatch, version, no_user_site, safe_path):
    from tests import _reference_playbook_command

    if safe_path and not hasattr(sys.flags, "safe_path"):
        pytest.skip("Python does not support safe-path mode")
    # Virtual environments can disable usercustomize even without -s.
    monkeypatch.setattr(sys, "executable", os.path.realpath(sys._base_executable))
    monkeypatch.setenv("PATH", os.path.dirname(sys.executable), prepend=os.pathsep)
    monkeypatch.delenv("PYTHONSAFEPATH", raising=False)
    monkeypatch.delenv("PYTHONNOUSERSITE", raising=False)
    monkeypatch.delenv("ANSIROLL_TEST_USERCUSTOMIZE", raising=False)
    monkeypatch.delenv("ANSIROLL_TEST_SITECUSTOMIZE", raising=False)
    if safe_path == "environment":
        monkeypatch.setenv("PYTHONSAFEPATH", "1")
    source = "inherited" if safe_path else "launcher"
    package = tmp_path / "lib" / "ansible"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text(
        "import csv, os, site, sys\nfrom parity_legacy_dependency import SOURCE\n"
        "assert csv.PARITY_TEST_MODULE\n"
        f"assert bool(sys.flags.no_user_site) is {no_user_site!r}\n"
        "assert ('ANSIROLL_TEST_USERCUSTOMIZE' in os.environ) is bool(site.ENABLE_USER_SITE)\n"
        "assert os.environ['ANSIROLL_TEST_SITECUSTOMIZE'] == '1'\n"
    )
    (package / "cli").mkdir()
    (package / "cli" / "playbook.py").write_text(
        "import ansible, sys\ndef main():\n"
        f"    assert not {no_user_site!r} or sys.flags.no_user_site\n"
        "    print(ansible.SOURCE)\n"
    )
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "parity_legacy_dependency.py").write_text("SOURCE = 'launcher'\n")
    options = ("s" if no_user_site else "") + ("P" if safe_path == "shebang" else "")
    if safe_path == "env-shebang":
        shebang = "#!/usr/bin/env -S python3 -s -P" if no_user_site else "#!/usr/bin/env -S python3 -P"
    else:
        shebang = f"#!{sys.executable} -{options}" if options else "#!/usr/bin/env python"
    legacy_body = (
        "import os, sys, ansible\n"
        f"assert ansible.SOURCE == {source!r}, ansible.SOURCE\n"
        f"assert not {no_user_site!r} or sys.flags.no_user_site\n"
        "print('ansible python module location = ' + os.path.dirname(ansible.__file__))\n"
    )
    body = legacy_body if version == "2.12.10" else "from ansible.cli.playbook import main\nmain()\n"
    (bin_dir / "ansible-playbook").write_text(f"{shebang}\n{body}")
    (tmp_path / "parity_legacy_dependency.py").write_text("SOURCE = 'inherited'\n")
    (tmp_path / "csv.py").write_text("PARITY_TEST_MODULE = True\n")
    (tmp_path / "usercustomize.py").write_text("import os\nos.environ['ANSIROLL_TEST_USERCUSTOMIZE'] = '1'\n")
    (tmp_path / "sitecustomize.py").write_text(
        "import os\n"
        "key = 'ANSIROLL_TEST_SITECUSTOMIZE'\n"
        "os.environ[key] = str(int(os.environ.get(key, '0')) + 1)\n"
        "with open('startup.log', 'a') as log:\n"
        "    log.write('sitecustomize\\n')\n"
    )
    monkeypatch.setenv("PYTHONPATH", str(tmp_path), prepend=os.pathsep)
    command = _reference_playbook_command(str(package / "__init__.py"), version)
    result = subprocess.run(
        command + ["--version"], cwd=tmp_path, env=_env(),
        capture_output=True, text=True, timeout=30,
    )
    assert result.returncode == 0, result.stderr
    expected = f"ansible python module location = {package}" if version == "2.12.10" else source
    assert result.stdout.strip() == expected
    assert (tmp_path / "startup.log").read_text().splitlines() == ["sitecustomize"]


def test_subprocess_compile_pins_the_pytest_ansible_package(tmp_path, monkeypatch):
    foreign = tmp_path / "foreign"
    package = foreign / "ansible"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text("raise RuntimeError('wrong Ansible selected')\n")
    monkeypatch.setenv("PYTHONPATH", str(foreign), prepend=os.pathsep)
    playbook = _write(tmp_path, "- hosts: localhost\n  gather_facts: false\n")
    output = tmp_path / "compiled.py"
    result = subprocess.run(
        ansiroll_compile_command() + [str(playbook), "-o", str(output)],
        cwd=tmp_path, env=_env(), capture_output=True, text=True, timeout=30,
    )
    assert result.returncode == 0, result.stderr
    assert output.is_file()


@pytest.mark.parametrize("reference", [False, True])
def test_parity_subprocess_imports_playbook_local_filter_helpers(tmp_path, monkeypatch, reference):
    dependencies = tmp_path / "dependencies"
    dependencies.mkdir()
    monkeypatch.setenv("PYTHONPATH", str(dependencies), prepend=os.pathsep)
    monkeypatch.delenv("PYTHONSAFEPATH", raising=False)
    monkeypatch.setenv("ANSIBLE_FILTER_PLUGINS", str(tmp_path / "filter_plugins"))
    filter_imports = ""
    if reference:
        filter_imports = (
            "import sys\nfrom pathlib import Path\n"
            "sys.path.insert(0, str(Path(__file__).resolve().parents[1]))\n"
        )
    playbook = _write(tmp_path, """
- hosts: localhost
  gather_facts: false
  tasks:
    - import_tasks: "{{ 'included' | parity_task_file }}"
""", {
        "tests.py": "def task_file(name):\n    return name + '.yml'\n",
        "filter_plugins/parity_filters.py": (
            filter_imports + "from tests import task_file\n"
            "class FilterModule:\n"
            "    def filters(self):\n"
            "        return {'parity_task_file': task_file}\n"
        ),
        "included.yml": "- debug: msg=selected-from-playbook\n",
    })
    output = tmp_path / "compiled.py"
    if reference:
        command = ansible_playbook_command() + ["-i", "localhost,", str(playbook)]
    else:
        command = ansiroll_compile_command() + [str(playbook), "-o", str(output)]
    result = subprocess.run(
        command, cwd=tmp_path, env=_env(), capture_output=True, text=True, timeout=30,
    )
    assert result.returncode == 0, result.stderr
    if reference:
        assert "selected-from-playbook" in result.stdout
    else:
        assert output.is_file()


def test_legacy_launcher_reports_unsupported_wrapper(tmp_path):
    from tests import _legacy_python_launcher

    wrapper = tmp_path / "ansible-playbook"
    wrapper.write_text("#!/bin/sh\nexport ANSIBLE_CONFIG=/some/config\nexec ansible-playbook \"$@\"\n")
    diagnostics = []
    assert _legacy_python_launcher(str(wrapper), "", diagnostics, associated=True) is None
    assert "cannot replay a non-Python launcher's initialization" in diagnostics[0]


@pytest.mark.parametrize("stale", [False, True])
@pytest.mark.parametrize("prefix", [
    "#!/usr/bin/python3\n",
    "#! /usr/bin/env python3\n",
    "#!/usr/bin/env -S python3\n",
    "#!/bin/sh\n'''exec' '/path with spaces/python3' \"$0\" \"$@\"\n' '''\n",
    "#!/bin/sh\n'''exec' '/user'\"'\"'s env/python3' \"$0\" \"$@\"\n' '''\n",
    "#!/bin/sh\n'''exec' \"/path with spaces/python3\" \"$0\" \"$@\"\n' '''\n",
    ("#!/bin/sh\n'''exec' /workspace/team@2/" + "long-component/" * 8
     + "venv/bin/python3 \"$0\" \"$@\"\n' '''\n"),
    ("#!/bin/sh\n'''exec' /workspace/team,2=parity:linux#1/" + "long-component/" * 8
     + "venv/bin/python3 \"$0\" \"$@\"\n' '''\n"),
    ("#!/bin/sh\n'''exec' /workspace/team\u3000two/" + "long-component/" * 8
     + "venv/bin/python3 \"$0\" \"$@\"\n' '''\n"),
    ("#!/bin/sh\n'''exec' /workspace/team[draft/" + "long-component/" * 8
     + "venv/bin/python3 \"$0\" \"$@\"\n' '''\n"),
    ("#!/bin/sh\n'''exec' /workspace/team{draft}/" + "long-component/" * 8
     + "venv/bin/python3.10d \"$0\" \"$@\"\n' '''\n"),
    "#!/bin/sh\n'''exec' \"$(dirname -- \"$(realpath -- \"$0\")\")\"/'python' \"$0\" \"$@\"\n' '''\n",
])
def test_legacy_fallback_verifies_launcher_against_selected_package(tmp_path, stale, prefix):
    import tests

    package = tmp_path / "ansible"
    scripts = package / "cli" / "scripts"
    scripts.mkdir(parents=True)
    stub = scripts / "ansible_cli_stub.py"
    stub.write_text("#!/usr/bin/env python\nstart_expected_release()\n")
    launcher = tmp_path / "ansible-playbook"
    startup = "start_stale_release()" if stale else "start_expected_release()"
    launcher.write_text(prefix + startup + "\n")
    diagnostics = []
    found = tests._legacy_python_launcher(
        str(launcher), str(package), diagnostics, associated=False)
    if stale:
        assert found is None
        assert "differs from the selected Ansible release" in diagnostics[0]
    else:
        assert found is not None and found[:2] == (str(launcher), ())


@pytest.mark.parametrize("interpreter", [
    "ANSIBLE_CONFIG=/custom /usr/bin/python3",
    "/workspace/team two/bin/python3",
    "/workspace/team\ttwo/bin/python3",
    "/workspace/$TEAM/bin/python3",
    "/workspace/{old,new}/bin/python3",
    "/workspace/{old{draft},new}/bin/python3",
    "/workspace/team{-1..+3..+2}/bin/python3",
    "/workspace/team[12]/bin/python3",
    "/workspace/team[^]/bin/python3",
    "/workspace/team[]]/bin/python3",
    "/workspace/team?2/bin/python3",
    "/workspace/team*2/bin/python3",
    "/workspace/team;other/bin/python3",
])
def test_launcher_body_keeps_unrecognized_shell_initialization(monkeypatch, interpreter):
    import tests

    monkeypatch.setattr(tests, "_shell_preserves_braces", lambda: False)
    monkeypatch.setattr(tests, "_shell_preserves_path_pattern", lambda path: False)
    wrapper = (
        f"#!/bin/sh\n'''exec' {interpreter} \"$0\" \"$@\"\n"
        "' '''\nstart_expected_release()\n"
    )
    assert tests._launcher_body(wrapper) == wrapper


def test_launcher_body_accepts_the_current_interpreter_under_a_custom_name(tmp_path, monkeypatch):
    from tests import _launcher_body

    executable = tmp_path / "custom-cpython"
    monkeypatch.setattr(sys, "executable", str(executable))
    body = "start_expected_release()\n"
    wrapper = f"#!/bin/sh\n'''exec' '{executable}' \"$0\" \"$@\"\n' '''\n{body}"
    assert _launcher_body(wrapper) == body


@pytest.mark.parametrize("literal_braces", [True, False])
@pytest.mark.parametrize("matching_python", [True, False])
def test_legacy_launcher_with_brace_alternatives_requires_a_literal_shell(
    monkeypatch, literal_braces, matching_python,
):
    import tests

    executable = "/workspace/team{dev,prod}/" + "long-component/" * 8 + "venv/bin/python3"
    monkeypatch.setattr(sys, "executable", executable if matching_python else "/other/bin/python3")
    monkeypatch.setattr(tests, "_shell_preserves_braces", lambda: literal_braces)
    body = "start_expected_release()\n"
    wrapper = f"#!/bin/sh\n'''exec' {executable} \"$0\" \"$@\"\n' '''\n{body}"
    assert tests._launcher_body(wrapper) == (body if literal_braces else wrapper)


@pytest.mark.skipif(not os.path.isfile("/bin/sh"), reason="requires a POSIX shell")
@pytest.mark.parametrize("dirname", ["team[12]", "team*", "team?"])
@pytest.mark.parametrize("alternative_exists", [True, False])
def test_shell_probe_checks_whether_pathname_patterns_stay_literal(tmp_path, monkeypatch, dirname, alternative_exists):
    from tests import _shell_preserves_path_pattern

    monkeypatch.chdir(tmp_path)
    executable = tmp_path / dirname / "python3"
    executable.parent.mkdir()
    executable.touch()
    if alternative_exists:
        alternative = tmp_path / "team1" / "python3"
        alternative.parent.mkdir()
        alternative.touch()
    assert _shell_preserves_path_pattern(f"{dirname}/python3") is not alternative_exists


@pytest.mark.parametrize("stays_literal", [True, False])
def test_legacy_launcher_uses_the_shell_probe_for_pathname_patterns(monkeypatch, stays_literal):
    import tests

    executable = "/workspace/team[12]/venv/bin/python3"
    probes = []

    def check_pattern(path):
        probes.append(path)
        return stays_literal

    monkeypatch.setattr(tests, "_shell_preserves_path_pattern", check_pattern)
    body = "start_expected_release()\n"
    wrapper = f"#!/bin/sh\n'''exec' {executable} \"$0\" \"$@\"\n' '''\n{body}"
    assert tests._launcher_body(wrapper) == (body if stays_literal else wrapper)
    assert probes == [executable]


@pytest.mark.parametrize("stub_available", [True, False])
@pytest.mark.parametrize("shebang", [
    "#!/usr/bin/env -S ANSIBLE_CONFIG=/custom/ansible.cfg python3",
    "#!/usr/bin/env -S python3 -I",
    "#!/usr/bin/python3 -I",
])
def test_legacy_launcher_rejects_shebang_settings_before_replay(
    tmp_path, stub_available, shebang,
):
    import tests

    package = tmp_path / "ansible"
    if stub_available:
        scripts = package / "cli" / "scripts"
        scripts.mkdir(parents=True)
        (scripts / "ansible_cli_stub.py").write_text("#!/usr/bin/env python\nstart_expected_release()\n")
    launcher = tmp_path / "ansible-playbook"
    launcher.write_text(shebang + "\nstart_expected_release()\n")
    diagnostics = []
    assert tests._legacy_python_launcher(str(launcher), str(package), diagnostics, associated=True) is None
    assert "launcher shebang cannot be replayed" in diagnostics[0]


@pytest.mark.parametrize("relative_path", [False, True])
def test_pinning_reference_ansible_preserves_dependency_lookup_order(tmp_path, monkeypatch, relative_path):
    checkout = tmp_path / "checkout"
    package = checkout / "ansible"
    package.mkdir(parents=True)
    init = package / "__init__.py"
    init.write_text("from parity_dependency import SOURCE\n")
    (checkout / "parity_dependency.py").write_text("SOURCE = 'checkout'\n")
    dependencies = tmp_path / "dependencies"
    dependencies.mkdir()
    (dependencies / "parity_dependency.py").write_text("SOURCE = 'inherited'\n")
    monkeypatch.setenv("PYTHONPATH", dependencies.name if relative_path else str(dependencies))

    result = subprocess.run(
        [sys.executable, "-c",
         "import sys; from tests import _load_reference_ansible; "
         "_load_reference_ansible(sys.argv[1]); import ansible; print(ansible.SOURCE)",
         str(init)],
        cwd=tmp_path, env=_env(), capture_output=True, text=True, timeout=10, check=True,
    )
    assert result.stdout.strip() == "inherited"


@pytest.mark.parametrize("newline", ["\n", "\r\n"], ids=["lf", "crlf"])
def test_standalone_file_lookup_preserves_line_endings(tmp_path, newline):
    contents = newline.join(["first", "second", "", ""])
    (tmp_path / "line-endings.txt").write_bytes(contents.encode("utf-8"))
    messages, _ = _assert_parity(tmp_path, """
- hosts: localhost
  gather_facts: false
  tasks:
    - debug:
        msg: "{{ lookup('file', playbook_dir ~ '/line-endings.txt') }}"
    - debug:
        msg: "{{ lookup('file', playbook_dir ~ '/line-endings.txt', rstrip=true) }}"
    - debug:
        msg: "{{ lookup('file', playbook_dir ~ '/line-endings.txt', rstrip=false) }}"
""")
    stripped = "first" + newline + "second"
    assert messages == [stripped, stripped, contents]


def test_standalone_file_lookup_reads_utf8_in_ascii_locale(tmp_path):
    contents = "café\r\n"
    (tmp_path / "fixture.txt").write_bytes(contents.encode("utf-8"))
    playbook = _write(tmp_path, """
- hosts: localhost
  gather_facts: false
  tasks:
    - debug:
        msg: "{{ lookup('file', playbook_dir ~ '/fixture.txt', rstrip=false) }}"
""")
    expected = _ansible(playbook, tmp_path)
    assert expected[0] == [contents]
    script = tmp_path / "compiled.py"
    script.write_text(compile_playbook(str(playbook))[0], encoding="utf-8")
    env = dict(_env(), LC_ALL="C", PYTHONUTF8="0", PYTHONCOERCECLOCALE="0")
    result = subprocess.run([sys.executable, str(script)], cwd=tmp_path, env=env,
                            capture_output=True, encoding="utf-8", timeout=30)

    assert result.returncode == 0, result.stdout + result.stderr
    assert _summary(result.stdout, result.stderr) == expected


def test_untrusted_data_is_not_templated_again(tmp_path):
    msgs, _ = _assert_parity(tmp_path, r"""
- hosts: localhost
  gather_facts: false
  vars:
    base: BASE
    raw_var: "{% raw %}{{ base }}{% endraw %}"
    unsafe_var: !unsafe "{{ base }}"
    chain1: "{{ chain2 }}"
    chain2: "{{ base }}-2"
    nested_list: ["{{ base }}", "{{ chain1 }}"]
  tasks:
    - command: printf '%s' '{{ "{{" }} base }}'
      register: out
      changed_when: false
    - debug: msg="{{ out.stdout }}"
    - debug: msg="{{ raw_var }}"
    - debug: msg="{{ unsafe_var }}"
    - debug: msg="{{ lookup('file', 'data.txt') }}"
    - debug: msg="{{ '{{ base }}' }}"
    - debug: msg="{{ item }}"
      loop: ["{{ '{{' }} base }}"]
    - debug: msg="{{ chain1 }}"
    - debug: msg="{{ nested_list | join(',') }}"
""", {"data.txt": "{{ base }}"})
    assert msgs[:5] == ["{{ base }}"] * 5
    assert msgs[5] == ("{{ base }}" if MODERN_TEMPLATING else "BASE")
    assert msgs[-1] == "BASE,BASE-2"


def test_file_lookup_strips_trailing_whitespace_by_default(tmp_path):
    contents = " \tpayload \t\nsecond line \t\n\n"
    messages, _ = _assert_parity(tmp_path, """
- hosts: localhost
  gather_facts: false
  tasks:
    - debug:
        msg: "{{ lookup('file', playbook_dir ~ '/data.txt') }}"
    - debug:
        msg: "{{ lookup('file', playbook_dir ~ '/data.txt', rstrip=False) }}"
""", {"data.txt": contents})
    assert messages == [" \tpayload \t\nsecond line", contents]


@pytest.mark.parametrize("use_strategy", [False, True], ids=["standalone", "strategy"])
def test_file_lookup_followed_by_another_template_segment(tmp_path, use_strategy):
    from ansible import constants as C

    messages, _ = _assert_parity(tmp_path, """
- hosts: localhost
  gather_facts: false
  vars:
    empty_suffix: null
  tasks:
    - debug:
        msg: "{{ lookup('file', playbook_dir ~ '/data.txt') }}/{{ 'second' }}"
    - debug:
        msg: "{{ lookup('file', playbook_dir ~ '/data.txt') }}/{{ empty_suffix }}"
""", {"data.txt": "first"}, use_strategy=use_strategy)
    null_suffix = "None" if not MODERN_TEMPLATING and C.DEFAULT_JINJA2_NATIVE else ""
    assert messages == ["first/second", "first/" + null_suffix]


def test_file_lookup_with_null_strip_options(tmp_path):
    contents = " \tpayload \t\n\n"
    messages, _ = _assert_parity(tmp_path, """
- hosts: localhost
  gather_facts: false
  vars:
    null_strip: null
  tasks:
    - debug:
        msg: "{{ lookup('file', playbook_dir ~ '/data.txt', lstrip=null_strip, rstrip=null_strip) }}"
    - debug:
        msg: "{{ lookup('file', playbook_dir ~ '/data.txt', rstrip=false) }}"
""", {"data.txt": contents})
    expected_null = contents.rstrip() if Version(__version__) >= Version("2.14") else contents
    assert messages == [expected_null, contents]


@pytest.mark.parametrize(("option", "value"), [("lstrip", "[]"), ("rstrip", "{enabled: true}")])
def test_file_lookup_with_container_strip_options(tmp_path, option, value):
    contents = " \tpayload \t\n"
    path = _write(tmp_path, """
- hosts: localhost
  gather_facts: false
  vars:
    strip_option: VALUE
  tasks:
    - debug:
        msg: "{{ lookup('file', playbook_dir ~ '/data.txt', OPTION=strip_option) }}"
""".replace("VALUE", value).replace("OPTION", option), {"data.txt": contents})
    native, compiled = _ansible(path, tmp_path, raw=True), _ansiroll(path, tmp_path, raw=True)

    if not LEGACY_SETUP and not MODERN_TEMPLATING:
        for result in (native, compiled):
            assert result.returncode != 0, result.stdout + result.stderr
            assert "unhashable type" in result.stdout + result.stderr
    else:
        expected = contents.rstrip() if option == "lstrip" or LEGACY_SETUP else contents
        for result in (native, compiled):
            assert result.returncode == 0, result.stdout + result.stderr
            assert _summary(result.stdout, result.stderr)[0] == [expected]


@pytest.mark.skipif(LEGACY_SETUP or MODERN_TEMPLATING, reason="Core 2.12–2.18 rejects container strip options")
@pytest.mark.parametrize("error_mode", ["ignore", "warn"])
def test_file_lookup_strip_coercion_honors_error_mode(tmp_path, error_mode):
    path = _write(tmp_path, """
- hosts: localhost
  gather_facts: false
  vars:
    file_path: "{{ playbook_dir }}/data.txt"
    invalid_strip: []
  tasks:
    - debug:
        msg: >-
          {{ 'missing' if lookup('file', file_path, rstrip=invalid_strip, errors='MODE') is none else 'present' }} /
          {{ query('file', file_path, lstrip=invalid_strip, errors='MODE') | length }} /
          {{ lookup('file', file_path, rstrip=invalid_strip, wantlist=true, errors='MODE') | length }}
""".replace("MODE", error_mode), {"data.txt": "fixture"})
    native = _ansible(path, tmp_path, raw=True)
    compiled = _ansiroll(path, tmp_path, raw=True)
    for result in (native, compiled):
        assert result.returncode == 0, result.stdout + result.stderr
        assert _summary(result.stdout, result.stderr)[0] == ["missing / 0 / 0"]
        assert ("unhashable type" in result.stderr) == (error_mode == "warn")


def test_delegated_template_does_not_run_unused_block_lookups(tmp_path):
    marker = tmp_path / "lookup-marker"
    playbook = _write(tmp_path, """
- hosts: localhost
  gather_facts: false
  tasks:
    - block:
        - template:
            src: sample.j2
            dest: "{{ playbook_dir }}/one.txt"
          delegate_to: localhost
        - template:
            src: sample.j2
            dest: "{{ playbook_dir }}/two.txt"
          delegate_to: localhost
      vars:
        unused: "{{ lookup('pipe', 'printf x >> MARKER_PATH') }}"
""".replace("MARKER_PATH", str(marker)), {"sample.j2": "plain template\n"})
    expected = _ansible(playbook, tmp_path)
    assert not marker.exists()
    (tmp_path / "one.txt").unlink()
    (tmp_path / "two.txt").unlink()
    actual = _ansible(playbook, tmp_path, strategy="ansiroll.core.ansiroll")
    assert actual == expected
    assert not marker.exists()


def test_delegated_template_resolves_block_alias_in_file_scope(tmp_path, monkeypatch):
    monkeypatch.setenv("ANSIBLE_JINJA2_NATIVE", "false")
    year = "vars.details.year" if MODERN_TEMPLATING else "details.year"
    playbook = _write(tmp_path, """
- hosts: localhost
  gather_facts: false
  tasks:
    - block:
        - template:
            src: sample.j2
            dest: "{{ playbook_dir }}/output.txt"
          delegate_to: localhost
      vars:
        details:
          path: "{{ template_destpath }}"
          year: "{{ template_run_date.year }}"
""", {"sample.j2": "{{ details.path }}|{{ " + year + " }}\n"})
    output = tmp_path / "output.txt"
    expected = _ansible(playbook, tmp_path)
    expected_text = output.read_text()
    assert expected_text.startswith(str(output) + "|")
    output.unlink()
    assert _ansible(playbook, tmp_path, strategy="ansiroll.core.ansiroll") == expected
    assert output.read_text() == expected_text


@pytest.mark.skipif(MODERN_TEMPLATING, reason="legacy vars iteration exposes raw template text")
def test_delegated_template_vars_iteration_keeps_legacy_block_source(tmp_path, monkeypatch):
    monkeypatch.setenv("ANSIBLE_JINJA2_NATIVE", "False")
    playbook = _write(tmp_path, """
- hosts: localhost
  gather_facts: false
  tasks:
    - block:
        - template:
            src: sample.j2
            dest: "{{ playbook_dir }}/output.txt"
          delegate_to: localhost
          vars:
            scope_probe: "{{ vars.base_value }}"
      vars:
        base_value: ready
        alias: "prefix={{ base_value }}"
""", {"sample.j2": (
        "{{ alias }} / {{ scope_probe }} / "
        "{% for key, value in vars.items() if key == 'alias' %}{{ value }}{% endfor %}\n"
    )})
    output = tmp_path / "output.txt"
    expected = _ansible(playbook, tmp_path)
    assert output.read_text() == "prefix=ready / ready / prefix={{ base_value }}\n"
    output.unlink()
    assert _ansible(playbook, tmp_path, strategy="ansiroll.core.ansiroll") == expected
    assert output.read_text() == "prefix=ready / ready / prefix={{ base_value }}\n"


@pytest.mark.skipif(MODERN_TEMPLATING, reason="checks legacy non-native lookup location")
def test_delegated_template_resolves_legacy_block_lookup_on_controller(tmp_path, monkeypatch):
    monkeypatch.setenv("ANSIBLE_JINJA2_NATIVE", "false")
    monkeypatch.setenv("ANSIROLL_TEST_LOOKUP_HOST", "controller")
    interpreter = tmp_path / "agent-python"
    interpreter.write_text(
        "#!/bin/sh\nexport ANSIROLL_TEST_LOOKUP_HOST=agent\n"
        + "exec " + shlex.quote(sys.executable) + ' "$@"\n')
    interpreter.chmod(0o755)
    playbook = _write(tmp_path, """
- hosts: localhost
  gather_facts: false
  tasks:
    - block:
        - template:
            src: sample.j2
            dest: "{{ playbook_dir }}/output.txt"
          delegate_to: localhost
      vars:
        location: "{{ lookup('pipe', 'echo $ANSIROLL_TEST_LOOKUP_HOST') }}"
""", {"sample.j2": "location={{ location }}\n"})
    output = tmp_path / "output.txt"
    expected = _ansible(playbook, tmp_path, interpreter=str(interpreter))
    assert output.read_text() == "location=controller\n"
    output.unlink()
    assert _ansible(playbook, tmp_path, strategy="ansiroll.core.ansiroll",
                    interpreter=str(interpreter)) == expected
    assert output.read_text() == "location=controller\n"


@pytest.mark.skipif(not MODERN_TEMPLATING, reason="checks native template name resolution")
def test_delegated_template_resolves_referenced_block_lookup(tmp_path):
    playbook = _write(tmp_path, """
- hosts: localhost
  gather_facts: false
  tasks:
    - block:
        - template:
            src: sample.j2
            dest: "{{ playbook_dir }}/output.txt"
          delegate_to: localhost
      vars:
        referenced: >-
          {{ lookup('pipe', 'printf used >> ' ~ ((playbook_dir ~ '/lookups') | quote)) }}
        unused: >-
          {{ lookup('pipe', 'printf unused >> ' ~ ((playbook_dir ~ '/lookups') | quote)) }}
""", {"sample.j2": "{{ 'untouched' if true else referenced }}\n"})
    marker = tmp_path / "lookups"
    output = tmp_path / "output.txt"
    expected = _ansible(playbook, tmp_path)
    assert marker.read_text() == "used"
    marker.unlink()
    output.unlink()
    assert _ansible(playbook, tmp_path, strategy="ansiroll.core.ansiroll") == expected
    assert marker.read_text() == "used"


def test_delegated_template_alias_uses_file_text_mode(tmp_path, monkeypatch):
    from ansiroll.loader import _core_version

    monkeypatch.setenv("ANSIBLE_JINJA2_NATIVE", "true")
    monkeypatch.setenv("ANSIROLL_TEST_PREFIX", "controller")
    path = _write(tmp_path, """
- hosts: localhost
  gather_facts: false
  vars:
    empty: null
    alias: "{{ lookup('env', 'ANSIROLL_TEST_PREFIX') }}/{{ empty }}"
  tasks:
    - template:
        src: sample.j2
        dest: "{{ playbook_dir }}/rendered.txt"
      delegate_to: localhost
""", {"sample.j2": "prefix={{ alias }}\n"})
    output = tmp_path / "rendered.txt"
    expected = _ansible(path, tmp_path)
    expected_text = output.read_text()
    version = _core_version()
    suffix = "None" if version < (2, 12) or (2, 13) <= version < (2, 19) else ""
    assert expected_text == "prefix=controller/" + suffix + "\n"
    output.unlink()
    assert _ansible(path, tmp_path, strategy="ansiroll.core.ansiroll") == expected
    assert output.read_text() == expected_text


@pytest.mark.skipif(not MODERN_TEMPLATING, reason="modern Ansible resolves collection members lazily")
@pytest.mark.parametrize("scope", ["play", "task"])
@pytest.mark.parametrize(("expression", "expected_text"), [
    ("alias.available", "value=ready\n"),
    ("alias.missing", None),
    ("alias.missing | default('fallback')", "value=fallback\n"),
    ("alias.values() | first", None),
    ("alias.items() | first", None),
    ("alias | string", None),
    ("alias ~ ''", None),
    ("alias | pprint", None),
    ("alias.values() | pprint", None),
    ("alias.items() | pprint", None),
    ("alias.values() | default('fallback')", "value=fallback\n"),
    ("alias.items() | default('fallback')", "value=fallback\n"),
])
def test_delegated_template_resolves_only_read_alias_members(tmp_path, scope, expression, expected_text):
    definitions = """vars:
  alias: "{{ payload }}"
  payload:
    available: ready
    missing: "{{ absent_value }}"
"""
    play_vars = indent(definitions, "  ") if scope == "play" else ""
    task_vars = indent(definitions, "      ") if scope == "task" else ""
    path = _write(tmp_path, """
- hosts: localhost
  gather_facts: false
""" + play_vars + """  tasks:
    - template:
        src: sample.j2
        dest: "{{ playbook_dir }}/rendered.txt"
      delegate_to: localhost
""" + task_vars, {"sample.j2": "value={{ " + expression + " }}\n"})
    output = tmp_path / "rendered.txt"
    output.write_text("existing\n")
    native = _ansible(path, tmp_path)
    assert native[1][3] == ("1" if expected_text is None else "0")
    expected_text = expected_text or "existing\n"
    assert output.read_text() == expected_text
    if expression in ("alias.available", "alias.missing"):
        output.write_text("existing\n")
        assert _ansiroll(path, tmp_path) == native
        assert output.read_text() == expected_text
    output.write_text("existing\n")
    assert _ansible(path, tmp_path, strategy="ansiroll.core.ansiroll") == native
    assert output.read_text() == expected_text


@pytest.mark.skipif(not MODERN_TEMPLATING, reason="modern Ansible has a typed omit value")
def test_delegated_template_does_not_write_omit_alias(tmp_path):
    path = _write(tmp_path, """
- hosts: localhost
  gather_facts: false
  tasks:
    - template:
        src: sample.j2
        dest: "{{ playbook_dir }}/rendered.txt"
      delegate_to: localhost
      vars:
        alias: "{{ omit }}"
""", {"sample.j2": "{{ alias }}"})
    output = tmp_path / "rendered.txt"
    output.write_text("existing\n")
    native = _ansible(path, tmp_path)
    assert native[1][3] == "1"
    assert output.read_text() == "existing\n"
    assert _ansible(path, tmp_path, strategy="ansiroll.core.ansiroll")[1] == native[1]
    assert output.read_text() == "existing\n"


@pytest.mark.skipif(not MODERN_TEMPLATING, reason="modern delegated aliases defer undefined members")
@pytest.mark.parametrize("expression", ["alias | list | string", "alias[:] ~ ''"])
def test_delegated_template_validates_explicit_list_stringification(tmp_path, expression):
    path = _write(tmp_path, """
- hosts: localhost
  gather_facts: false
  vars:
    alias: "{{ payload }}"
    payload: [ready, "{{ absent_value }}"]
  tasks:
    - template:
        src: sample.j2
        dest: "{{ playbook_dir }}/rendered.txt"
      delegate_to: localhost
""", {"sample.j2": "{{ " + expression + " }}"})
    output = tmp_path / "rendered.txt"
    output.write_text("existing\n")
    native = _ansible(path, tmp_path)
    assert native[1][3] == "1"
    assert output.read_text() == "existing\n"
    assert _ansible(path, tmp_path, strategy="ansiroll.core.ansiroll") == native
    assert output.read_text() == "existing\n"


@pytest.mark.skipif(not MODERN_TEMPLATING, reason="modern file stringification validates its inputs")
@pytest.mark.parametrize(("expression", "expected"), [
    ("[missing] | string | default('fallback')", "fallback"),
    ("(1, 2) | string", "(1, 2)"),
    ("[(1, 2)] | string", "[(1, 2)]"),
    ("(1, 2) ~ ''", "(1, 2)"),
])
def test_delegated_template_explicit_stringification(tmp_path, expression, expected):
    path = _write(tmp_path, """
- hosts: localhost
  gather_facts: false
  tasks:
    - template:
        src: sample.j2
        dest: "{{ playbook_dir }}/rendered.txt"
      delegate_to: localhost
""", {"sample.j2": "{{ " + expression + " }}"})
    output = tmp_path / "rendered.txt"
    native = _ansible(path, tmp_path)
    assert output.read_text() == expected
    output.unlink()
    assert _ansible(path, tmp_path, strategy="ansiroll.core.ansiroll") == native
    assert output.read_text() == expected


@pytest.mark.skipif(not MODERN_TEMPLATING, reason="modern file rendering can default undefined mapping views")
@pytest.mark.parametrize("method", ["items", "values"])
def test_delegated_template_can_default_an_agent_mapping_view(tmp_path, method):
    path = _write(tmp_path, """
- hosts: localhost
  gather_facts: false
  vars:
    alias: "{{ payload.METHOD() }}"
    payload:
      available: ready
      missing: "{{ absent_value }}"
  tasks:
    - template:
        src: sample.j2
        dest: "{{ playbook_dir }}/rendered.txt"
      delegate_to: localhost
""".replace("METHOD", method), {"sample.j2": "{{ alias | default('fixture') }}"})
    output = tmp_path / "rendered.txt"
    native = _ansible(path, tmp_path)
    assert native[1][3] == "0"
    assert output.read_text() == "fixture"
    output.unlink()
    assert _ansible(path, tmp_path, strategy="ansiroll.core.ansiroll") == native
    assert output.read_text() == "fixture"


@pytest.mark.skipif(not MODERN_TEMPLATING, reason="modern file views propagate deferred markers")
@pytest.mark.parametrize("fallback", [False, True])
def test_delegated_template_can_default_after_first_mapping_value(tmp_path, fallback):
    source = "{{ alias.values() | first" + (" | default('fixture')" if fallback else "") + " }}"
    path = _write(tmp_path, """
- hosts: localhost
  gather_facts: false
  vars:
    alias: "{{ payload }}"
    payload:
      missing: "{{ absent_value }}"
      available: ready
  tasks:
    - template:
        src: sample.j2
        dest: "{{ playbook_dir }}/rendered.txt"
      delegate_to: localhost
""", {"sample.j2": source})
    output = tmp_path / "rendered.txt"
    output.write_text("original")
    native = _ansible(path, tmp_path)
    expected = "fixture" if fallback else "original"
    assert output.read_text() == expected
    output.write_text("original")
    assert _ansible(path, tmp_path, strategy="ansiroll.core.ansiroll") == native
    assert output.read_text() == expected


@pytest.mark.skipif(not MODERN_TEMPLATING, reason="modern Ansible has a typed omit value")
@pytest.mark.parametrize(("source", "expected"), [
    ("{{ alias }}", "{'available': 'ready'}"),
    (" {{ alias }}", " {'available': 'ready'}"),
    ("{{ alias }}\n\n", "{'available': 'ready'}\n\n"),
    ("{{ alias.values() | list }}", "['ready']"),
    (" {{ alias | string }}", " {'available': 'ready', 'omitted': <<Omit>>}"),
    ("{{ alias ~ '' }}", "{'available': 'ready', 'omitted': <<Omit>>}"),
])
def test_delegated_template_handles_nested_omit(tmp_path, source, expected):
    path = _write(tmp_path, """
- hosts: localhost
  gather_facts: false
  vars:
    alias: "{{ payload }}"
    payload:
      available: ready
      omitted: "{{ omit }}"
  tasks:
    - template:
        src: sample.j2
        dest: "{{ playbook_dir }}/rendered.txt"
      delegate_to: localhost
""", {"sample.j2": source})
    output = tmp_path / "rendered.txt"
    native = _ansible(path, tmp_path)
    assert output.read_text() == expected
    output.unlink()
    assert _ansible(path, tmp_path, strategy="ansiroll.core.ansiroll") == native
    assert output.read_text() == expected


@pytest.mark.skipif(not MODERN_TEMPLATING, reason="ordinary task alias deferral requires modern Ansible")
def test_delegated_template_resolves_alias_in_file_context(tmp_path):
    path = _write(tmp_path, """
- hosts: localhost
  gather_facts: false
  tasks:
    - template:
        src: "{{ stamp }}.j2"
        dest: "{{ playbook_dir }}/rendered.txt"
      delegate_to: localhost
      vars:
        stamp: "{{ lookup('fixture_counter') }}"
""", {
        "1.j2": "{{ stamp }}",
        "lookup_plugins/fixture_counter.py": """
try:
    from ansible.plugins.lookup import LookupBase
except ImportError:
    class LookupBase:
        def __init__(self, **kwargs):
            pass

class LookupModule(LookupBase):
    count = 0

    def run(self, terms, variables=None, **kwargs):
        type(self).count += 1
        return [str(type(self).count)]
""",
    })
    output = tmp_path / "rendered.txt"
    native = _ansible(path, tmp_path)
    expected = output.read_text()
    assert expected == "2"
    output.unlink()
    assert _ansible(path, tmp_path, strategy="ansiroll.core.ansiroll") == native
    assert output.read_text() == expected


@pytest.mark.skipif(not MODERN_TEMPLATING, reason="ordinary task alias deferral requires modern Ansible")
def test_delegated_template_preserves_current_host_task_bindings(tmp_path):
    path = _write(tmp_path, """
- hosts: localhost
  gather_facts: false
  tasks:
    - set_fact:
        source: inventory
    - template:
        src: sample.j2
        dest: "{{ playbook_dir }}/rendered.txt"
      delegate_to: localhost
      when: hostvars[inventory_hostname].alias == 'INVENTORY'
      vars:
        alias: "{{ source | upper }}"
        labels: [first, second]
""", {"sample.j2": "{{ hostvars[inventory_hostname].alias }}\n"
                   "{{ hostvars[inventory_hostname].labels | join(',') }}\n"})
    assert _ansible(path, tmp_path, strategy="ansiroll.core.ansiroll")[1][3] == "0"
    assert (tmp_path / "rendered.txt").read_text() == "INVENTORY\nfirst,second\n"


@pytest.mark.parametrize("src", ["sites/app.j2", "sites/{{ site }}.j2"])
def test_delegated_template_uses_original_role_search_path(tmp_path, src):
    path = _write(tmp_path, """
- hosts: localhost
  gather_facts: false
  vars:
    site: app
  roles: [web]
""", {
        "roles/web/tasks/main.yml": (
            '- template:\n'
            f'    src: "{src}"\n'
            '    dest: "{{ playbook_dir }}/rendered.txt"\n'
            '  delegate_to: localhost\n'
        ),
        "roles/web/templates/sites/app.j2": "role template from {{ template_fullpath }}\n",
        "sites/app.j2": "working directory file\n",
    })
    output = tmp_path / "rendered.txt"
    expected = _ansible(path, tmp_path)
    expected_text = "role template from " + str(tmp_path / "roles/web/templates/sites/app.j2") + "\n"
    assert output.read_text() == expected_text
    output.unlink()
    assert _ansible(path, tmp_path, strategy="ansiroll.core.ansiroll") == expected
    assert output.read_text() == expected_text


@pytest.mark.parametrize("parent_traversal", [False, True], ids=["external-link", "parent-traversal"])
def test_delegated_template_uses_local_loader_for_symlink_sources(tmp_path, parent_traversal):
    project = tmp_path / "project"
    src = "current/../app.j2" if parent_traversal else "shared.j2"
    path = _write(project, """
- hosts: localhost
  gather_facts: false
  roles: [web]
""", {
        "roles/web/tasks/main.yml": (
            '- template:\n'
            f'    src: "{src}"\n'
            '    dest: "{{ playbook_dir }}/rendered.txt"\n'
            '  delegate_to: localhost\n'
        ),
        "roles/web/templates/app.j2": "normalized path\n",
        "roles/web/templates/releases/app.j2": "non-normalized path\n",
    })
    templates = project / "roles/web/templates"
    if parent_traversal:
        (templates / "releases/live").mkdir()
        (templates / "current").symlink_to("releases/live", target_is_directory=True)
        expected_text = "normalized path\n"
    else:
        shared = tmp_path / "shared.j2"
        shared.write_text("external role template\n")
        (templates / src).symlink_to(shared)
        expected_text = "external role template\n"
    output = project / "rendered.txt"
    expected = _ansible(path, project)
    assert output.read_text() == expected_text
    output.unlink()
    assert _ansible(path, project, strategy="ansiroll.core.ansiroll") == expected
    assert output.read_text() == expected_text


def test_delegated_template_decrypts_vault_and_honors_check_mode(tmp_path, monkeypatch):
    from ansible.parsing.vault import VaultLib, VaultSecret

    password = tmp_path / "vault-password"
    password.write_text("synthetic-vault-password\n")
    monkeypatch.setenv("ANSIBLE_VAULT_PASSWORD_FILE", str(password))
    secret = VaultSecret(b"synthetic-vault-password")
    vault = VaultLib([("default", secret)])
    path = _write(tmp_path, """
- hosts: localhost
  gather_facts: false
  vars:
    value: ready
  tasks:
    - template:
        src: encrypted.j2
        dest: "{{ playbook_dir }}/check-only.txt"
      delegate_to: localhost
      check_mode: true
      diff: false
      register: suppressed
    - assert:
        quiet: true
        that: suppressed.diff | default([]) | length == 0
    - template:
        src: encrypted.j2
        dest: "{{ playbook_dir }}/rendered.txt"
      delegate_to: localhost
""")
    (tmp_path / "encrypted.j2").write_bytes(vault.encrypt(b"decrypted={{ value }}\n", secret=secret))
    expected = _ansible(path, tmp_path, diff=True)
    result = tmp_path / "rendered.txt"
    assert result.read_bytes() == b"decrypted=ready\n"
    assert not (tmp_path / "check-only.txt").exists()
    result.unlink()
    assert _ansible(path, tmp_path, strategy="ansiroll.core.ansiroll", diff=True) == expected
    assert result.read_bytes() == b"decrypted=ready\n"
    assert not (tmp_path / "check-only.txt").exists()


@pytest.mark.parametrize("strategy", ["linear", "ansiroll.core.ansiroll"])
def test_delegated_template_redacts_registered_diff(tmp_path, strategy):
    path = _write(tmp_path, """
- hosts: localhost
  gather_facts: false
  vars:
    hide_output: true
  tasks:
    - template:
        src: source.j2
        dest: "{{ playbook_dir }}/output.txt"
      delegate_to: localhost
      no_log: "{{ hide_output }}"
      register: saved
    - assert:
        quiet: true
        that:
          - saved.diff[0].before == ''
          - "'no_log: true' in saved.diff[0].after"
""", {"source.j2": "new synthetic text\n", "output.txt": "old synthetic text\n"})
    messages, recap = _ansible(path, tmp_path, strategy=strategy, diff=True)
    assert recap[3] == "0", messages
    assert (tmp_path / "output.txt").read_text() == "new synthetic text\n"


@pytest.mark.parametrize("delegated", [False, True], ids=["standalone", "delegated"])
@pytest.mark.parametrize(("source", "value", "newline", "expected"), [
    ("{{ value }}\n", "ready", "\n", b"ready\n"),
    ("{{ value }}\n\n", "ready", "\n", b"ready\n\n"),
    ("{{ value }}\n\n", "ready", "\r\n", b"ready\r\n\r\n"),
    ("\t{{ value }}  \n", "ready", "\n", b"\tready  \n"),
    ("{{ value -}}\n", "ready", "\n", b"ready\n"),
    ("{{ value }}\n", "ready\n", "\n", b"ready\n"),
    ("{{ value -}}\r\n\r\n", "ready\n", "\n", b"ready\n"),
    ("{{ value -}}\n", "ready", "\r\n", b"ready\r\n"),
    ("{{ value -}}\n", 42, "\n", b"42" if MODERN_TEMPLATING else b"42\n"),
    ("first\n{% if true %}second{% endif -%}\n", None, "\r\n", b"first\r\nsecond\r\n"),
    ("#jinja2: newline_sequence: '\\r\\n'\nfirst\n{% if true %}second{% endif -%}\n",
     None, "\n", b"first\r\nsecond\r\n" if Version("2.14") <= Version(__version__) < Version("2.19")
     else b"first\r\nsecond\n"),
    ("#jinja2: trim_blocks: False\n", None, "\n", b"" if MODERN_TEMPLATING else b"\n"),
    ("hello{# note -#} \n", None, "\n", b"hello\n"),
    ("hello\r\n{% set x = 1 -%}\r\n\r\n", None, "\n", b"hello\n"),
    ("{{ value }}{# note -#}\n", 42, "\n", b"42" if MODERN_TEMPLATING else b"42\n"),
    ("{# note -#}\n", None, "\n", b"" if MODERN_TEMPLATING else b"\n"),
    ("alpha\r\nbeta\r\n", None, "\n", b"alpha\r\nbeta\r\n" if MODERN_TEMPLATING else b"alpha\nbeta\n"),
    pytest.param("{% set value = 42 %}{{ value -}}\n", None, "\n", b"42",
                 marks=pytest.mark.skipif(not MODERN_TEMPLATING, reason="native full-template scalar")),
    pytest.param("answer={{ none }}\n", None, "\n",
                 b"answer=None\n" if Version(__version__) < Version("2.19.1") else b"answer=\n",
                 marks=pytest.mark.skipif(not MODERN_TEMPLATING, reason="modern None output segments")),
    pytest.param("{{ 42 }}{{ none }}\n", None, "\n",
                 b"42None\n" if Version(__version__) < Version("2.19.1") else b"42",
                 marks=pytest.mark.skipif(not MODERN_TEMPLATING, reason="modern None output segments")),
    ("{% if true %}{{ true }}{% endif %}", None, "\n", b"True"),
    ("{% if true %}{{ [true, 'ready'] }}{% endif %}", None, "\n", b"[True, 'ready']"),
    ("{% if true %}{{ {'value': true} }}{% endif %}", None, "\n", b"{'value': True}"),
    (" {{ value }}\n", True, "\n", b" True\n"),
    pytest.param(" {{ none }}\n", None, "\n",
                 b" None\n" if Version(__version__) < Version("2.19.1") else b" \n",
                 id="padded-none",
                 marks=pytest.mark.skipif(not MODERN_TEMPLATING, reason="modern None output segments")),
    pytest.param("{{ true }}", None, "\n", b"True",
                 id="bare-boolean",
                 marks=pytest.mark.skipif(not MODERN_TEMPLATING, reason="bare native file output")),
    pytest.param("{{ {'flag': true} }}", None, "\n", b"{'flag': True}",
                 id="bare-mapping",
                 marks=pytest.mark.skipif(not MODERN_TEMPLATING, reason="bare native file output")),
    pytest.param(" {{ [omit, value] }}\n", "ready", "\n", b" ['ready']\n",
                 id="padded-list-omit",
                 marks=pytest.mark.skipif(not MODERN_TEMPLATING, reason="native container omit semantics")),
    pytest.param("{{ {'keep': [1, omit, 2], 'drop': omit} }}", None, "\n", b"{'keep': [1, 2]}",
                 id="bare-nested-omit",
                 marks=pytest.mark.skipif(not MODERN_TEMPLATING, reason="native container omit semantics")),
    pytest.param("prefix {{ [1, {'drop': omit}, omit, 2] }}\n", None, "\n", b"prefix [1, {}, 2]\n",
                 id="mixed-nested-omit",
                 marks=pytest.mark.skipif(not MODERN_TEMPLATING, reason="native container omit semantics")),
    pytest.param(" {{ missing | default(omit) }}\n", None, "\n", b" \n",
                 marks=pytest.mark.skipif(not MODERN_TEMPLATING, reason="native scalar omit semantics")),
])
def test_template_file_preserves_single_expression_whitespace(tmp_path, delegated, source, value, newline, expected):
    path = _write(tmp_path, """
- hosts: localhost
  gather_facts: false
  vars:
    value: TEMPLATE_VALUE
  tasks:
    - template:
        src: sample.j2
        dest: "{{ playbook_dir }}/rendered.txt"
        newline_sequence: TEMPLATE_NEWLINE
""".replace("TEMPLATE_VALUE", json.dumps(value)).replace("TEMPLATE_NEWLINE", json.dumps(newline))
                  + ("      delegate_to: localhost\n" if delegated else ""), {"sample.j2": source})
    output = tmp_path / "rendered.txt"
    summary = _ansible(path, tmp_path)
    assert output.read_bytes() == expected
    output.unlink()
    actual = _ansible(path, tmp_path, strategy="ansiroll.core.ansiroll") if delegated else _ansiroll(path, tmp_path)
    assert actual == summary
    assert output.read_bytes() == expected


@pytest.mark.skipif(not MODERN_TEMPLATING, reason="native file container output")
@pytest.mark.parametrize("delegated", [False, True], ids=["standalone", "delegated"])
def test_template_file_materializes_shared_lazy_container_once(tmp_path, delegated):
    marker = tmp_path / "lookups"
    path = _write(tmp_path, """
- hosts: localhost
  gather_facts: false
  vars:
    data:
      stamp: "{{ lookup('pipe', 'printf x >> ' ~ ((playbook_dir ~ '/lookups') | quote) ~ '; printf ready') }}"
  tasks:
    - template:
        src: sample.j2
        dest: "{{ playbook_dir }}/rendered.txt"
""" + ("      delegate_to: localhost\n" if delegated else ""),
                  {"sample.j2": "{% set d = data %}{{ [d, d] }}"})
    output = tmp_path / "rendered.txt"
    expected = _ansible(path, tmp_path)
    assert marker.read_text() == "x"
    assert output.read_bytes() == b"[{'stamp': 'ready'}, {'stamp': 'ready'}]"
    marker.unlink()
    output.unlink()
    actual = _ansible(path, tmp_path, strategy="ansiroll.core.ansiroll") if delegated else _ansiroll(path, tmp_path)
    assert actual == expected
    assert marker.read_text() == "x"
    assert output.read_bytes() == b"[{'stamp': 'ready'}, {'stamp': 'ready'}]"


@pytest.mark.skipif(not MODERN_TEMPLATING, reason="native file container output")
def test_template_file_serializes_nested_markup_as_text(tmp_path):
    path = _write(tmp_path, """
- hosts: localhost
  gather_facts: false
  vars:
    literal: !unsafe "{{ placeholder }}"
  tasks:
    - template:
        src: sample.j2
        dest: "{{ playbook_dir }}/rendered.txt"
""", {"sample.j2": "{{ [literal | safe, '<x>' | escape] }}"})
    output = tmp_path / "rendered.txt"
    expected = _ansible(path, tmp_path)
    assert output.read_bytes() == b"['{{ placeholder }}', '&lt;x&gt;']"
    output.unlink()
    assert _ansiroll(path, tmp_path) == expected
    assert output.read_bytes() == b"['{{ placeholder }}', '&lt;x&gt;']"


@pytest.mark.parametrize(("task_options", "header"), [
    ("", 'trim_blocks: "False"'),
    ("", 'newline_sequence: "X"'),
    ("", "unknown_option: 1"),
    ("", 'comment_start_string: "{{"'),
    ("        comment_start_string: null\n", None),
    ("        comment_end_string: null\n", None),
    ('        comment_start_string: !unsafe "{{"\n', 'comment_start_string: "[["'),
])
def test_modern_template_rejects_invalid_delimiters_or_header_without_writing(tmp_path, task_options, header):
    if not MODERN_TEMPLATING:
        pytest.skip("modern Core validates the template header")
    path = _write(tmp_path, """
- hosts: localhost
  gather_facts: false
  tasks:
    - template:
        src: sample.j2
        dest: "{{ playbook_dir }}/rendered.txt"
""" + task_options, {"sample.j2": (f"#jinja2: {header}\n" if header else "") + "plain template\n",
                      "rendered.txt": "original"})
    for run in (_ansible, _ansiroll):
        _, recap = run(path, tmp_path)
        assert recap[3] == "1"
        assert (tmp_path / "rendered.txt").read_text() == "original"


def test_template_file_honors_block_closing_modifier(tmp_path):
    from jinja2 import Environment, TemplateSyntaxError

    source = "{% if true +%}\nline\n{% endif %}\nnext\n{% raw %}raw{% endraw +%}\nlast\n"
    path = _write(tmp_path, """
- hosts: localhost
  gather_facts: false
  tasks:
    - template:
        src: sample.j2
        dest: "{{ playbook_dir }}/rendered.txt"
        trim_blocks: true
""", {"sample.j2": source})
    output = tmp_path / "rendered.txt"
    actual = _ansiroll(path, tmp_path)
    assert output.read_bytes() == b"\nline\nnext\nraw\nlast\n"
    try:
        Environment(trim_blocks=True).parse(source)
    except TemplateSyntaxError:
        # Older controllers use a Jinja release without the bundled backport.
        return
    output.unlink()
    assert _ansible(path, tmp_path) == actual
    assert output.read_bytes() == b"\nline\nnext\nraw\nlast\n"


def test_legacy_template_keeps_valid_header_options_alongside_an_unknown_key(tmp_path):
    if MODERN_TEMPLATING:
        pytest.skip("legacy Core ignores unknown template header options")
    path = _write(tmp_path, """
- hosts: localhost
  gather_facts: false
  tasks:
    - template:
        src: sample.j2
        dest: "{{ playbook_dir }}/rendered.txt"
""", {"sample.j2": "#jinja2: unknown_option: 1, trim_blocks: False\nstart{# note #}\nend\n"})
    output = tmp_path / "rendered.txt"
    _, recap = _ansible(path, tmp_path)
    assert recap[3] == "0"
    assert output.read_bytes() == b"start\nend\n"
    output.unlink()
    _, recap = _ansiroll(path, tmp_path)
    assert recap[3] == "0"
    assert output.read_bytes() == b"start\nend\n"


@pytest.mark.skipif(Version(__version__) < Version("2.11"), reason="custom comment arguments require Core 2.11+")
@pytest.mark.parametrize("delegated", [False, True], ids=["standalone", "delegated"])
def test_template_file_honors_comments_and_trim_blocks(tmp_path, delegated):
    path = _write(tmp_path, """
- hosts: localhost
  gather_facts: false
  tasks:
    - template:
        src: comment.j2
        dest: "{{ playbook_dir }}/comment.txt"
DELEGATION    - template:
        src: block.j2
        dest: "{{ playbook_dir }}/trimmed.txt"
DELEGATION    - template:
        src: block.j2
        dest: "{{ playbook_dir }}/untrimmed.txt"
        trim_blocks: false
DELEGATION    - template:
        src: custom.j2
        dest: "{{ playbook_dir }}/custom.txt"
        comment_start_string: "[["
        comment_end_string: "]]"
DELEGATION    - template:
        src: header.j2
        dest: "{{ playbook_dir }}/header.txt"
DELEGATION    - template:
        src: line-directives.j2
        dest: "{{ playbook_dir }}/line-directives.txt"
DELEGATION    - template:
        src: overlapping-comment.j2
        dest: "{{ playbook_dir }}/overlapping-comment.txt"
        comment_start_string: !unsafe '{{#'
        comment_end_string: '#}}'
DELEGATION""".replace("DELEGATION", "      delegate_to: localhost\n" if delegated else ""), {
        "comment.j2": "{# internal note #}",
        "block.j2": "{% if true %}\nhello{% endif %}\n",
        "custom.j2": "A {# literal\n[[ internal note ]]",
        "header.j2": "#jinja2: trim_blocks: False\n{% if true %}\nhello{% endif %}\n",
        "line-directives.j2": "#jinja2: line_statement_prefix: '%', line_comment_prefix: '##'\n"
                              "% if true\nhello\n% endif\n## private\n",
        "overlapping-comment.j2": "{{# private #}}",
    })
    outputs = {name: tmp_path / (name + ".txt") for name in (
        "comment", "trimmed", "untrimmed", "custom", "header", "line-directives", "overlapping-comment",
    )}

    summary = _ansible(path, tmp_path)
    expected = {name: output.read_bytes() for name, output in outputs.items()}
    assert expected["comment"] == b""
    assert expected["trimmed"].startswith(b"hello")
    assert expected["untrimmed"].startswith(b"\nhello")
    assert expected["header"].startswith(b"\nhello")
    assert expected["custom"].startswith(b"A {# literal")
    assert expected["line-directives"].strip() == b"hello"
    assert expected["overlapping-comment"] == b""
    for output in outputs.values():
        output.unlink()
    result = _ansible(path, tmp_path, strategy="ansiroll.core.ansiroll") if delegated else _ansiroll(path, tmp_path)
    assert result == summary
    assert {name: output.read_bytes() for name, output in outputs.items()} == expected


def test_standalone_template_file_concatenates_buffered_native_values(tmp_path):
    path = _write(tmp_path, """
- hosts: localhost
  gather_facts: false
  tasks:
    - template:
        src: sample.j2
        dest: "{{ playbook_dir }}/rendered.txt"
""", {"sample.j2": """{% macro hello() %}Hello {{ 42 }}{% endmacro -%}
{% set capture %}Capture {{ 43 }}{% endset -%}
{{ hello() }}|{{ capture }}|{% filter upper %}Filter {{ 44 }}{% endfilter %}
"""})
    output = tmp_path / "rendered.txt"
    expected = _ansible(path, tmp_path)
    assert output.read_bytes() == b"Hello 42|Capture 43|FILTER 44\n"
    output.unlink()
    assert _ansiroll(path, tmp_path) == expected
    assert output.read_bytes() == b"Hello 42|Capture 43|FILTER 44\n"


@pytest.mark.parametrize(("template", "options", "expected_text"), [
    ("a{# note +#}\nb\n", "", b"a\nb\n"),
    ("12private34", "        comment_start_string: 12\n        comment_end_string: 34\n", b""),
    ('#jinja2: comment_start_string: "{{", comment_end_string: "}}"\n{{ 6 * 7 }}\n', "", None),
    ("plain text\n", '        comment_start_string: !unsafe "{{"\n', None),
])
def test_standalone_template_file_matches_comment_delimiter_handling(tmp_path, template, options, expected_text):
    if options and Version(__version__) < Version("2.11"):
        pytest.skip("custom comment arguments require Core 2.11+")
    path = _write(tmp_path, """
- hosts: localhost
  gather_facts: false
  tasks:
    - template:
        src: sample.j2
        dest: "{{ playbook_dir }}/rendered.txt"
""" + options, {"sample.j2": template})
    output = tmp_path / "rendered.txt"
    output.write_bytes(b"existing\n")
    expected = _ansible(path, tmp_path)
    if expected_text is None and not MODERN_TEMPLATING and (not options or Version(__version__) < Version("2.15")):
        expected_text = output.read_bytes()
    assert expected[1][3] == ("1" if expected_text is None else "0")
    content = b"existing\n" if expected_text is None else expected_text
    assert output.read_bytes() == content
    output.write_bytes(b"existing\n")
    assert _ansiroll(path, tmp_path) == expected
    assert output.read_bytes() == content


@pytest.mark.skipif(Version(__version__) >= Version("2.11"), reason="requires Core 2.10 copy argument handling")
def test_template_file_leaves_unsupported_comment_arguments_to_copy(tmp_path):
    path = _write(tmp_path, """
- hosts: localhost
  gather_facts: false
  tasks:
    - template:
        src: sample.j2
        dest: "{{ playbook_dir }}/rendered.txt"
        comment_start_string: "[["
        comment_end_string: "]]"
""", {"sample.j2": "a[[literal]]b\n"})
    output = tmp_path / "rendered.txt"
    output.write_bytes(b"existing\n")
    expected = _ansible(path, tmp_path)
    assert expected[1][3] == "1"
    assert output.read_bytes() == b"existing\n"
    assert _ansiroll(path, tmp_path) == expected
    assert output.read_bytes() == b"existing\n"


@pytest.mark.skipif(MODERN_TEMPLATING, reason="legacy template-file expression formatting")
@pytest.mark.parametrize(("expression", "expected"), [("true", b"True\n"), ("[true, 1]", b"[True, 1]\n")])
def test_legacy_template_header_preserves_expression_formatting(tmp_path, expression, expected):
    path = _write(tmp_path, """
- hosts: localhost
  gather_facts: false
  tasks:
    - template:
        src: sample.j2
        dest: "{{ playbook_dir }}/rendered.txt"
""", {"sample.j2": "#jinja2: trim_blocks: False\n{{ " + expression + " }}\n"})
    output = tmp_path / "rendered.txt"
    native = _ansible(path, tmp_path)
    assert output.read_bytes() == expected
    output.unlink()
    assert _ansiroll(path, tmp_path) == native
    assert output.read_bytes() == expected


def test_template_file_newline_mode_does_not_affect_later_expressions():
    from ansiroll.runtime import Runtime

    templater = Runtime({}, "", {}).templater
    source = '{{ "a\nb" }}'
    assert templater.render_string(source, {}, file_newline="\r\n") == "a\r\nb"
    assert templater.render_string(source, {}, file_newline="\n") == "a\nb"
    assert templater.render_string(source, {}) == "a\nb"


@pytest.mark.skipif(not Version("2.13") <= Version(__version__) < Version("2.19"),
                    reason="legacy native finalizer for template files")
@pytest.mark.parametrize("delegated", [False, True], ids=["standalone", "delegated"])
def test_template_file_restores_newline_after_legacy_native_null(tmp_path, monkeypatch, delegated):
    monkeypatch.setenv("ANSIBLE_JINJA2_NATIVE", "True")
    monkeypatch.setattr(C, "DEFAULT_JINJA2_NATIVE", True)
    path = _write(tmp_path, """
- hosts: localhost
  gather_facts: false
  vars: {value: null}
  tasks:
    - template:
        src: sample.j2
        dest: "{{ playbook_dir }}/rendered.txt"
""" + ("      delegate_to: localhost\n" if delegated else ""), {"sample.j2": "{{ value }}\n"})
    output = tmp_path / "rendered.txt"
    _ansible(path, tmp_path)
    assert output.read_bytes() == b"None\n"
    output.unlink()
    if delegated:
        _ansible(path, tmp_path, strategy="ansiroll.core.ansiroll")
    else:
        _ansiroll(path, tmp_path)
    assert output.read_bytes() == b"None\n"


@pytest.mark.skipif(Version(__version__) < Version("2.13"), reason="older cores stringify undefined collection members")
@pytest.mark.parametrize("delegated", [False, True], ids=["standalone", "delegated"])
def test_template_file_does_not_overwrite_destination_for_undefined_collection_member(tmp_path, delegated):
    output = tmp_path / "rendered.txt"
    output.write_text("existing content\n")
    _, recap = _assert_parity(tmp_path, """
- hosts: localhost
  gather_facts: false
  tasks:
    - template:
        src: sample.j2
        dest: "{{ playbook_dir }}/rendered.txt"
""" + ("      delegate_to: localhost\n" if delegated else ""),
                              {"sample.j2": " {{ [missing] }}\n"}, use_strategy=delegated)
    assert recap[3] == "1"
    assert output.read_text() == "existing content\n"


@pytest.mark.skipif(MODERN_TEMPLATING, reason="legacy templates render omit placeholder text")
@pytest.mark.parametrize("delegated", [False, True], ids=["standalone", "delegated"])
def test_legacy_template_file_keeps_omit_text_between_whitespace(tmp_path, delegated):
    path = _write(tmp_path, """
- hosts: localhost
  gather_facts: false
  tasks:
    - template:
        src: sample.j2
        dest: "{{ playbook_dir }}/rendered.txt"
""" + ("      delegate_to: localhost\n" if delegated else ""),
                  {"sample.j2": " {{ missing | default(omit) }}\n"})
    output = tmp_path / "rendered.txt"
    summary = _ansible(path, tmp_path)
    assert re.fullmatch(r" __omit_place_holder__\w+\n", output.read_text())
    output.unlink()
    actual = _ansible(path, tmp_path, strategy="ansiroll.core.ansiroll") if delegated else _ansiroll(path, tmp_path)
    assert actual == summary
    assert re.fullmatch(r" __omit_place_holder__\w+\n", output.read_text())


def test_delegated_template_reads_current_host_task_alias(tmp_path, monkeypatch):
    monkeypatch.setenv("ANSIROLL_TEST_PREFIX", "controller")
    path = _write(tmp_path, """
- hosts: localhost
  gather_facts: false
  tasks:
    - template:
        src: sample.j2
        dest: "{{ playbook_dir }}/rendered.txt"
      delegate_to: localhost
      vars:
        alias: "{{ lookup('env', 'ANSIROLL_TEST_PREFIX') }}/tail"
        payload: "{{ {'values': hostvars[inventory_hostname].values()} }}"
""", {"sample.j2": "prefix={{ hostvars[inventory_hostname].alias }}\n"
                      "type={{ payload['values'] | type_debug }}\n"})
    _, recap = _ansible(path, tmp_path, strategy="ansiroll.core.ansiroll")
    assert recap == ("1", "1", "0", "0", "0", "0", "0")
    assert (tmp_path / "rendered.txt").read_text() == "prefix=controller/tail\ntype=list\n"


def test_role_defaults_and_group_vars_still_resolve_nested_templates(tmp_path):
    _assert_parity(tmp_path, """
- hosts: localhost
  gather_facts: false
  roles: [r]
  tasks:
    - debug: msg="{{ from_group }} {{ hostvars['localhost'].from_group }}"
""", {
        "roles/r/defaults/main.yml":
            "inner: I\nouter: '{{ inner }}-O'\n"
            "items_: ['{{ outer }}']\nmapping: {k: '{{ outer }}'}\n",
        "roles/r/tasks/main.yml":
            "- debug: msg=\"{{ outer }} {{ items_[0] }} {{ mapping.k }}\"\n",
        "group_vars/all.yml": "g: G\nfrom_group: '{{ g }}!'\n",
    })


@pytest.mark.parametrize("use_strategy", [False, True], ids=["standalone", "strategy"])
def test_controller_authored_vars_preserve_template_provenance(tmp_path, use_strategy):
    vars_files = "" if use_strategy else "  vars_files: [sample.yml, literals.yml]\n"
    register = "\n      register: inclusion" if MODERN_TEMPLATING else ""
    include = """
    - ansible.builtin.include_vars: {file: sample.yml, name: included}%s
    - ansible.builtin.include_vars: literals.yml
""" % register if use_strategy else ""
    prefix = "included." if use_strategy else ""
    playbook = r"""
- hosts: localhost
  gather_facts: false
  vars:
    label: sample
%(vars_files)s  tasks:%(include)s
    - command:
        argv: [printf, '%%s', '{{ "{{" }} label }}-module']
      delegate_to: localhost
      register: output
      changed_when: false
    - debug:
        msg: >-
          {{ %(prefix)sauthored }} / {{ %(prefix)snested[0].value }} /
          {{ literal }} / {{ output.stdout }}
""" % {"vars_files": vars_files, "include": include, "prefix": prefix}
    if use_strategy:
        playbook += r"""
    - debug:
        msg: >-
          {{ authored is defined | lower }} / {{ ansible_facts.included is defined | lower }}
"""
        if register:
            playbook += r"""
    - debug:
        msg: "{{ inclusion.ansible_facts.included.authored }}"
"""
        playbook += r"""
    - ansible.builtin.include_vars: sample.yml
    - debug:
        msg: "{{ authored }} / {{ literal }}"
- hosts: localhost
  gather_facts: false
  vars:
    label: later
  tasks:
    - debug:
        msg: "{{ included.authored }} / {{ authored }} / {{ literal }}"
"""
        if register:
            playbook += r"""
    - debug:
        msg: >-
          {{ inclusion.ansible_facts.included.nested[0].value }} /
          {{ inclusion.ansible_facts.included.nested[0].literal }} /
          {{ inclusion.ansible_facts.included.nested[0].count }} /
          {{ inclusion.ansible_facts.included.nested[0].word }} /
          {{ output.stdout }}
"""
    messages, recap = _assert_parity(tmp_path, playbook, {
        "sample.yml": (
            "authored: '{{ label }}-authored'\n"
            "nested:\n"
            "  - value: '{{ label }}-nested'\n"
            "    literal: !unsafe '{{ label }}-included-literal'\n"
            "    count: 7\n"
            "    word: plain\n"
        ),
        "literals.yml": "literal: !unsafe '{{ label }}-literal'\n",
    }, use_strategy=use_strategy)

    assert recap[3] == "0"
    assert messages[0] == (
        "sample-authored / sample-nested / {{ label }}-literal / {{ label }}-module"
    )
    if use_strategy:
        assert messages[1] == "false / false"
        expected = [
            "sample-authored / {{ label }}-literal",
            "later-authored / later-authored / {{ label }}-literal",
        ]
        if register:
            expected.insert(0, "sample-authored")
            expected.append(
                "later-nested / {{ label }}-included-literal / 7 / plain / {{ label }}-module"
            )
        assert messages[2:] == expected


@pytest.mark.skipif(not MODERN_TEMPLATING, reason="modern include_vars register provenance")
def test_looped_include_vars_keeps_each_registered_definition_across_plays(tmp_path):
    messages, _ = _assert_parity(tmp_path, """
- hosts: localhost
  gather_facts: false
  vars:
    label: first
  tasks:
    - include_vars: {file: "{{ item }}.yml", name: data}
      loop: [authored, skipped, literal]
      when: item != 'skipped'
      register: inclusion
- hosts: localhost
  gather_facts: false
  vars:
    label: second
  tasks:
    - debug:
        msg: >-
          {{ inclusion.results[0].ansible_facts.data.value }} /
          {{ inclusion.results[1] is skipped | lower }} /
          {{ inclusion.results[2].ansible_facts.data.value }}
""", {
        "authored.yml": "value: '{{ label }}'\n",
        "literal.yml": "value: !unsafe '{{ label }}'\n",
    }, use_strategy=True)
    assert messages == ["second / true / {{ label }}"]


@pytest.mark.skipif(not MODERN_TEMPLATING, reason="modern Templar parity")
@pytest.mark.parametrize("expression", ["vars", "vars | to_json | from_json"])
def test_magic_variable_mappings_flatten_without_recursion(tmp_path, expression):
    nested_vars_check = (
        "all_vars.msg.vars.label == 'sample' and 'vars' not in all_vars.msg.vars"
        if Version(__version__) >= Version("2.20") else "'vars' not in all_vars.msg"
    )
    path = _write(tmp_path, """
- hosts: localhost
  gather_facts: false
  vars:
    label: sample
    alias: '{{ label }}'
    __ansiroll_label: user-provided
    nested: {leaf: '{{ label }}'}
  tasks:
    - no_log: true
      block:
        - debug: {msg: '{{ hostvars }}'}
          register: all_hosts
        - debug: {msg: '{{ hostvars.localhost }}'}
          register: one_host
        - debug: {msg: '{{ %s }}'}
          register: all_vars
    - assert:
        that:
          - all_hosts.msg | type_debug == 'dict'
          - all_hosts.msg.localhost.inventory_hostname == 'localhost'
          - one_host.msg | type_debug == 'dict'
          - one_host.msg.inventory_hostname == 'localhost'
          - all_vars.msg | type_debug == 'dict'
          - all_vars.msg.hostvars is defined
          - all_vars.msg['__ansiroll_label'] == 'user-provided'
          - "'__ansiroll_controller_config' not in all_vars.msg"
          - "%s"
          - all_vars.msg.nested.leaf == 'sample'
          - all_vars.msg.alias == 'sample'
          - all_vars.msg.one_host.msg.inventory_hostname == 'localhost'
""" % (expression, nested_vars_check))
    _, linear_recap = _ansible(path, tmp_path)
    _, ansiroll_recap = _ansible(path, tmp_path, strategy="ansiroll.core.ansiroll")
    assert ansiroll_recap == linear_recap == ("4", "0", "0", "0", "0", "0", "0")


def test_template_and_copy_content_fail_on_undefined_variables(tmp_path):
    out = tmp_path / "out"
    out.mkdir()
    path = _write(tmp_path, """
- hosts: localhost
  gather_facts: false
  vars:
    out: %s
    d: fine
  tasks:
    - template: {src: bad.j2, dest: "{{ out }}/bad.txt"}
      ignore_errors: true
    - copy:
        content: "a {{ undefined_var }} b"
        dest: "{{ out }}/copy.txt"
      ignore_errors: true
    - template: {src: ok.j2, dest: "{{ out }}/ok.txt"}
""" % json.dumps(str(out)), {
        "bad.j2": "head\n{{ undefined_var }}\ntail\n",
        "ok.j2": "ok={{ d }}\n",
    })
    results = []
    for run in (_ansible, _ansiroll):
        results.append(run(path, tmp_path))
        # Only the valid template is written; nothing partial or empty.
        assert sorted(os.listdir(str(out))) == ["ok.txt"]
        assert (out / "ok.txt").read_text() == "ok=fine\n"
        (out / "ok.txt").unlink()
    assert results[1] == results[0]


def test_when_errors_fail_instead_of_skipping(tmp_path):
    _assert_parity(tmp_path, """
- hosts: localhost
  gather_facts: false
  vars: {typo: {}}
  tasks:
    - debug: msg=A
      when: undefined_var
      ignore_errors: true
    - debug: msg=B
      when: typo.x > 3
      ignore_errors: true
    - debug: msg=C
      when: 1/0 == 1
      ignore_errors: true
    - debug: msg=D
      when: undefined_var is defined
    - debug: msg=L
      loop: [1]
      when: undefined_var
      ignore_errors: true
    - block:
        - debug: msg=INBLOCK
      when: undefined_var
    - debug: msg=NOT_REACHED
""")


@pytest.mark.parametrize("use_strategy", [False, True], ids=["standalone", "strategy"])
def test_ordinary_loop_resolves_index_name_once(tmp_path, use_strategy):
    messages, recap = _assert_parity(tmp_path, """
- hosts: localhost
  gather_facts: false
  vars:
    index_name: position
    position: shadowed
    observed: []
  tasks:
    - set_fact:
        index_name: changed_name
        observed: "{{ observed + [ansible_index_var ~ ':' ~ position ~ ':' ~ item] }}"
      loop: [one, two]
      loop_control:
        index_var: "{{ index_name }}"
    - debug: {msg: "{{ observed | join(', ') }}"}
    - debug: {msg: empty loop should skip}
      loop: []
      loop_control:
        index_var: "{{ undefined_index_name }}"
""", use_strategy=use_strategy)
    assert messages == ["position:0:one, position:1:two"]
    assert recap == ("2", "0", "0", "0", "1", "0", "0")


@pytest.mark.parametrize("use_strategy", [False, True], ids=["standalone", "strategy"])
@pytest.mark.parametrize(("index_source", "legacy_name"), [
    ('"{{ name }}"', "bad-name"),
    ('"{{ name }} "', "bad-name "),
    ("|\n          {{ 'position' }}", "position\n"),
    ('!unsafe "unchanged{# comment #}"', "unchanged{# comment #}"),
    ('""', "absent"),
])
def test_ordinary_loop_validates_resolved_index_name(tmp_path, use_strategy, index_source, legacy_name):
    modern_loop_controls = Version(__version__) >= Version("2.21")
    messages, recap = _assert_parity(tmp_path, """
- hosts: localhost
  gather_facts: false
  vars:
    name: bad-name
  tasks:
    - debug: {msg: "index={{ ansible_index_var | default('absent') }}"}
      loop: [one]
      loop_control:
        index_var: INDEX_SOURCE
      register: outcome
      ignore_errors: true
    - debug:
        msg: >-
          {{ 'invalid-name' if outcome is failed and outcome.msg is search("Invalid 'index_var'") else 'accepted' }}
""".replace("INDEX_SOURCE", index_source), use_strategy=use_strategy)
    if modern_loop_controls:
        assert messages[-1:] == ["invalid-name"]
        assert recap[-1] == "1"
    else:
        assert messages == ["index=" + legacy_name, "accepted"]


@pytest.mark.skipif(not MODERN_TEMPLATING, reason="modern Core omits individual template segments")
def test_ordinary_loop_renders_comment_alias_and_omit_in_index(tmp_path):
    messages, _ = _assert_parity(tmp_path, """
- hosts: localhost
  gather_facts: false
  vars:
    name: "position{# comment #}"
  tasks:
    - debug: {msg: "index={{ position }}"}
      loop: [sample]
      loop_control:
        index_var: '{{ name }}'
    - debug: {msg: "index={{ prepost }}"}
      loop: [sample]
      loop_control:
        index_var: 'pre{{ omit }}post'
""")
    assert messages == ["index=0", "index=0"]


@pytest.mark.skipif(not MODERN_TEMPLATING or Version(__version__) >= Version("2.21"),
                    reason="Core 2.19 and 2.20 accept stringified collection names")
def test_ordinary_loop_drops_omit_in_index_collection(tmp_path):
    messages, _ = _assert_parity(tmp_path, """
- hosts: localhost
  gather_facts: false
  tasks:
    - debug: {msg: sample}
      loop: [one]
      loop_control:
        index_var: '{{ [omit] }}'
      register: saved
    - debug:
        msg: '{{ saved.results[0].ansible_index_var }}'
""")
    assert messages[-1] == "[]"


def test_tree_shake_preserves_ordinary_comment_only_loop_controls(tmp_path):
    path = _write(tmp_path, """
- hosts: localhost
  gather_facts: false
  tasks:
    - debug: {msg: "index={{ position }}"}
      loop: [one, two]
      when: position == 0
      loop_control:
        index_var: "position{# comment #}"
        label: "chosen{# comment #}"
""")
    src, _ = compile_playbook(str(path), extra_vars={"position": -1}, tree_shake=True)
    script = tmp_path / "compiled.py"
    script.write_text(src)
    proc = subprocess.run([sys.executable, str(script)], cwd=tmp_path, env=_env(),
                          capture_output=True, text=True, timeout=120)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "ok: [localhost] => (item=chosen)" in proc.stdout
    assert _summary(proc.stdout)[0] == ["index=0"]


@pytest.mark.parametrize("freeze", [False, True], ids=["tree-shake", "freeze"])
def test_compiler_keeps_conditions_that_read_dynamic_loop_index(tmp_path, freeze):
    condition = "alias == 0" if freeze else "position == 0"
    path = _write(tmp_path, """
- hosts: localhost
  gather_facts: false
  vars:
    position: -1
    alias: '{{ position }}'
  tasks:
    - block:
        - debug: {msg: "index={{ position }}"}
          loop: [one, two]
          loop_control:
            index_var: "{{ 'position' }}"
      when: CONDITION
""".replace("CONDITION", condition))
    source, _ = compile_playbook(str(path), freeze_playbook_vars=freeze, tree_shake=not freeze,
                                 extra_vars={} if freeze else {"position": -1})
    script = tmp_path / "compiled.py"
    script.write_text(source)
    proc = subprocess.run([sys.executable, str(script)], cwd=tmp_path, env=_env(),
                          capture_output=True, text=True, timeout=120)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert _summary(proc.stdout, proc.stderr) == _ansible(path, tmp_path)


@pytest.mark.parametrize("source", ["23", "'{{ authored_index }}'"])
def test_ordinary_loop_keeps_typed_index_until_core_215(tmp_path, source):
    if Version(__version__) >= Version("2.21"):
        pytest.skip("Core 2.21 requires identifiers")
    messages, _ = _assert_parity(tmp_path, """
- hosts: localhost
  gather_facts: false
  vars:
    authored_index: 23
  tasks:
    - set_fact:
        observed_index: "{{ ansible_index_var | type_debug }}={{ ansible_index_var }}"
      loop: [one]
      loop_control:
        index_var: INDEX
    - debug: {msg: "{{ observed_index }}"}
""".replace("INDEX", source))
    assert messages == ["int=23" if Version(__version__) < Version("2.15") else "str=23"]


@pytest.mark.skipif(not Version("2.15") <= Version(__version__) < Version("2.19"),
                    reason="legacy native Core stringifies index names after conversion")
def test_ordinary_loop_finalizes_native_index_name(tmp_path, monkeypatch):
    monkeypatch.setenv("ANSIBLE_JINJA2_NATIVE", "True")
    monkeypatch.setattr(C, "DEFAULT_JINJA2_NATIVE", True)
    messages, _ = _assert_parity(tmp_path, """
- hosts: localhost
  gather_facts: false
  tasks:
    - debug: {msg: "index={{ ansible_index_var }}"}
      loop: [one]
      loop_control:
        index_var: "{{ '[1,2]' }}"
""")
    assert messages == ["index=[1, 2]"]


@pytest.mark.skipif(Version(__version__) < Version("2.21"), reason="modern loop metadata")
def test_ordinary_loop_uses_live_implicit_label_and_warns_on_collision(tmp_path):
    path = _write(tmp_path, """
- hosts: localhost
  gather_facts: false
  tasks:
    - debug: {msg: "item={{ item }}"}
      loop: [one]
      loop_control:
        index_var: "{{ 'item' }}"
""")
    for proc in (_ansible(path, tmp_path, raw=True), _ansiroll(path, tmp_path, raw=True)):
        assert proc.returncode == 0, proc.stdout + proc.stderr
        assert "ok: [localhost] => (item=0)" in proc.stdout
        assert "The variable 'item' is used more than once." in proc.stderr


@pytest.mark.parametrize("suffix", [" ", "\n"])
def test_ordinary_loop_preserves_label_padding(tmp_path, suffix):
    path = _write(tmp_path, """
- hosts: localhost
  gather_facts: false
  tasks:
    - debug: {msg: sample}
      loop: [one]
      loop_control:
        label: LABEL_SOURCE
""".replace("LABEL_SOURCE", json.dumps("{{ 'chosen' }}" + suffix)))
    for proc in (_ansible(path, tmp_path, raw=True), _ansiroll(path, tmp_path, raw=True)):
        assert proc.returncode == 0, proc.stdout + proc.stderr
        assert "ok: [localhost] => (item=chosen" + suffix + ")" in proc.stdout


@pytest.mark.skipif(not Version("2.14") <= Version(__version__) < Version("2.15"),
                    reason="Core 2.14 validates omission before returning a typed index")
@pytest.mark.parametrize(("expression", "expected"), [
    ("{{ omit }}", "absent"),
    ("{{ 'False' }}", "absent"),
    ("{{ 'False' | string }}", "False"),
])
def test_legacy_214_omission_and_boolean_loop_index(tmp_path, monkeypatch, expression, expected):
    monkeypatch.setenv("ANSIBLE_JINJA2_NATIVE", "False")
    monkeypatch.setattr(C, "DEFAULT_JINJA2_NATIVE", False)
    messages, _ = _assert_parity(tmp_path, """
- hosts: localhost
  gather_facts: false
  tasks:
    - debug: {msg: "index={{ ansible_index_var | default('absent') }}"}
      loop: [one]
      loop_control:
        index_var: INDEX_SOURCE
""".replace("INDEX_SOURCE", json.dumps(expression)))
    assert messages == ["index=" + expected]


@pytest.mark.skipif(Version(__version__) >= Version("2.21"), reason="legacy label errors fail the item")
@pytest.mark.parametrize("use_strategy", [False, True], ids=["standalone", "strategy"])
def test_legacy_loop_label_error_preserves_failure_with_colliding_index(tmp_path, use_strategy):
    path = _write(tmp_path, """
- hosts: localhost
  gather_facts: false
  tasks:
    - debug: {msg: sample}
      loop: [one]
      loop_control:
        index_var: "{{ 'failed' }}"
        label: "{{ missing_label }}"
      register: recorded
      ignore_errors: true
    - debug: {msg: "failed={{ recorded.results[0].failed }}"}
""")
    for proc in (_ansible(path, tmp_path, raw=True),
                 _ansible(path, tmp_path, strategy="ansiroll.core.ansiroll", raw=True)
                 if use_strategy else _ansiroll(path, tmp_path, raw=True)):
        assert proc.returncode == 0, proc.stdout + proc.stderr
        assert "Failed to template loop_control.label" in proc.stdout + proc.stderr
        assert _summary(proc.stdout, proc.stderr)[0][-1:] == ["failed=True"]


@pytest.mark.parametrize("use_strategy", [False, True], ids=["standalone", "strategy"])
def test_undefined_loop_label_uses_version_specific_outcome(tmp_path, use_strategy):
    modern_labels = Version(__version__) >= Version("2.21")
    path = _write(tmp_path, """
- hosts: localhost
  gather_facts: false
  tasks:
    - debug: {msg: "value-{{ item }}"}
      changed_when: true
      loop: [first, second]
      loop_control:
        label: "{{ outcome.msg if item == 'first' else missing_label }}"
      register: outcome
      ignore_errors: true
    - debug:
        msg: >-
          {{ outcome is failed }}/{{ outcome.results[1].changed }}/{{ outcome.results[1].warnings | default([]) | length }}
""")
    native = _ansible(path, tmp_path, raw=True)
    actual = (_ansible(path, tmp_path, strategy="ansiroll.core.ansiroll", raw=True)
              if use_strategy else _ansiroll(path, tmp_path, raw=True))
    for proc in (native, actual):
        output = proc.stdout + proc.stderr
        assert proc.returncode == 0, output
        assert "changed: [localhost] => (item=value-first)" in output
        if modern_labels:
            assert "changed: [localhost] => (item=second)" in output
            assert "[WARNING]: Failed to template loop_control label" in output
            assert '"False/True/1"' in output
        else:
            assert "Failed to template loop_control.label" in output
            assert '"True/True/0"' in output
    assert _summary(actual.stdout, actual.stderr)[1] == _summary(native.stdout, native.stderr)[1]


@pytest.mark.skipif(Version(__version__) < Version("2.21"), reason="uses modern item label fallback")
@pytest.mark.parametrize("binding", ["position", "ansible_loop_var", "ansible_index_var"])
def test_undefined_loop_label_uses_live_loop_binding(tmp_path, binding):
    proc = _ansiroll(_write(tmp_path, """
- hosts: localhost
  gather_facts: false
  tasks:
    - debug: {msg: unreachable}
      when: false
      loop: [one]
      loop_control:
        loop_var: BINDING
        index_var: "{{ 'BINDING' }}"
        label: "{{ missing_label }}"
""".replace("BINDING", binding)), tmp_path, raw=True)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "skipping: [localhost] => (item=0)" in proc.stdout
    assert "[WARNING]: Failed to template loop_control label" in proc.stderr


@pytest.mark.skipif(Version(__version__) >= Version("2.21"), reason="checks legacy label failure flags")
@pytest.mark.parametrize("use_strategy", [False, True], ids=["standalone", "strategy"])
def test_legacy_loop_label_failure_retains_raw_failed_flags(tmp_path, use_strategy):
    path = _write(tmp_path, """
- hosts: localhost
  gather_facts: false
  tasks:
    - debug: {msg: example}
      failed_when: false
      loop: [one]
      register: result
      loop_control:
        label: "{{ missing_label }}"
    - debug:
        msg: "{{ result.failed }}/{{ result.results[0].failed }}/{{ result.results[0].failed_when_result }}"
""")
    for proc in (_ansible(path, tmp_path, raw=True),
                 _ansible(path, tmp_path, strategy="ansiroll.core.ansiroll", raw=True)
                 if use_strategy else _ansiroll(path, tmp_path, raw=True)):
        assert proc.returncode == 0, proc.stdout + proc.stderr
        assert "Failed to template loop_control.label" in proc.stdout + proc.stderr
        messages, recap = _summary(proc.stdout, proc.stderr)
        assert messages[-1:] == ["True/True/False"]
        assert recap == ("2", "0", "0", "0", "0", "0", "0")


@pytest.mark.skipif(Version(__version__) >= Version("2.21"), reason="legacy labels abort on rendering errors")
def test_legacy_loop_label_error_is_not_suppressed_by_failed_when(tmp_path):
    path = _write(tmp_path, """
- hosts: localhost
  gather_facts: false
  tasks:
    - debug: {msg: example}
      failed_when: false
      loop: [one]
      loop_control:
        label: "{{ 1 // 0 }}"
""")
    assert _ansiroll(path, tmp_path)[1] == _ansible(path, tmp_path)[1]


@pytest.mark.skipif(not MODERN_TEMPLATING, reason="modern Core rejects range values before index validation")
def test_ordinary_loop_rejects_range_as_index_name(tmp_path):
    messages, recap = _assert_parity(tmp_path, """
- hosts: localhost
  gather_facts: false
  tasks:
    - debug: {msg: unexpected}
      loop: [one]
      loop_control:
        index_var: '{{ range(2) }}'
""")
    assert messages == []
    assert recap[3] == "1"


def test_nested_render_restores_loop_context(tmp_path):
    msgs, _ = _assert_parity(tmp_path, """
- hosts: localhost
  gather_facts: false
  vars:
    base: B
    lst: ["{{ base }}-x"]
  tasks:
    - debug: msg="{{ lst[0] ~ lookup('vars', 'item') }}"
      loop: [a, b]
""")
    assert msgs == ["B-xa", "B-xb"]


def test_fileglob_paths_are_baked_and_delivered_as_data(tmp_path):
    source = tmp_path / "files" / "item.txt"
    dest = tmp_path / "copied.txt"
    playbook = _write(tmp_path, """
- hosts: localhost
  gather_facts: false
  tasks:
    - copy:
        src: "{{ item }}"
        dest: %s
      with_fileglob: ["*.txt"]
    - debug:
        msg: "{{ item | basename }}"
      with_fileglob: ["*.txt"]
""" % json.dumps(str(dest)), {"files/item.txt": "fixture"})

    plays, _ = parse_playbook(str(playbook))
    copy_task = next(task for block in plays[0]["tasks"] for task in block.get("block", [])
                     if task.get("action", "").split(".")[-1] == "copy")
    assert copy_task["loop"] == [{"__ansiroll_unsafe__": str(source)}]
    assert copy_task["_baked"] == {str(source): "fixture"}
    expected = _ansible(playbook, tmp_path)
    assert dest.read_text() == "fixture"
    dest.unlink()
    assert _ansiroll(playbook, tmp_path) == expected
    assert dest.read_text() == "fixture"


def test_playbook_dir_template_src_from_another_role_is_baked(tmp_path):
    dest = tmp_path / "rendered.txt"
    playbook = _write(tmp_path, """
- hosts: localhost
  gather_facts: false
  roles: [a]
""", {
        "roles/a/tasks/main.yml": """
- template:
    src: "{{ playbook_dir }}/roles/b/templates/conf.j2"
    dest: %s
- debug: msg="{{ playbook_dir }}"
""" % json.dumps(str(dest)),
        "roles/a/templates/own.j2": "unrelated",
        "roles/b/templates/conf.j2": "value={{ 1 + 1 }}",
    })
    expected = _ansible(playbook, tmp_path)
    assert expected[0] == [str(tmp_path)]
    assert dest.read_text() == "value=2"
    dest.unlink()
    src, _ = compile_playbook(str(playbook))
    # The target has no controller tree, so the template must come from the artifact.
    (tmp_path / "roles/b/templates/conf.j2").unlink()
    script = tmp_path / "compiled.py"
    script.write_text(src)
    proc = subprocess.run(
        [sys.executable, str(script)],
        cwd=str(tmp_path), env=_env(), capture_output=True, text=True,
    )
    assert _summary(proc.stdout + "\n" + proc.stderr) == expected
    assert dest.read_text() == "value=2"


def test_looped_playbook_dir_template_src_is_baked_under_its_absolute_path(tmp_path):
    playbook = _write(tmp_path, """
- hosts: localhost
  gather_facts: false
  vars: {names: [conf]}
  roles: [a]
""", {
        "roles/a/tasks/main.yml": """
- template:
    src: "{{ playbook_dir }}/roles/b/templates/{{ item }}.j2"
    dest: %s/out-{{ item }}
  loop: "{{ names }}"
""" % str(tmp_path),
        "roles/a/templates/own.j2": "unrelated",
        "roles/b/templates/conf.j2": "value={{ 1 + 1 }}",
    })
    dest = tmp_path / "out-conf"
    expected = _ansible(playbook, tmp_path)
    assert dest.read_text() == "value=2"
    dest.unlink()
    src, _ = compile_playbook(str(playbook))
    (tmp_path / "roles/b/templates/conf.j2").unlink()
    script = tmp_path / "compiled.py"
    script.write_text(src)
    proc = subprocess.run(
        [sys.executable, str(script)],
        cwd=str(tmp_path), env=_env(), capture_output=True, text=True,
    )
    assert _summary(proc.stdout + "\n" + proc.stderr) == expected
    assert dest.read_text() == "value=2"


def test_looped_playbook_dir_src_bakes_nested_items_and_doubled_separators(tmp_path):
    playbook = _write(tmp_path, """
- hosts: localhost
  gather_facts: false
  vars: {names: [flat, nested/conf]}
  tasks:
    - template:
        src: "{{ playbook_dir }}/templates//{{ item }}.j2"
        dest: "%s/out-{{ item | basename }}"
      loop: "{{ names }}"
""" % str(tmp_path), {
        "templates/flat.j2": "flat={{ 1 + 1 }}",
        "templates/nested/conf.j2": "nested={{ 1 + 2 }} {{ template_fullpath | basename }}",
    })
    expected = _ansible(playbook, tmp_path)
    assert (tmp_path / "out-conf").read_text() == "nested=3 conf.j2"
    src, _ = compile_playbook(str(playbook))
    for name in ("out-flat", "out-conf", "templates/flat.j2", "templates/nested/conf.j2"):
        (tmp_path / name).unlink()
    script = tmp_path / "compiled.py"
    script.write_text(src)
    proc = subprocess.run(
        [sys.executable, str(script)],
        cwd=str(tmp_path), env=_env(), capture_output=True, text=True,
    )
    assert _summary(proc.stdout + "\n" + proc.stderr) == expected
    assert (tmp_path / "out-flat").read_text() == "flat=2"
    assert (tmp_path / "out-conf").read_text() == "nested=3 conf.j2"


def test_looped_src_directly_under_playbook_dir_falls_back_not_to_the_role_tree(tmp_path):
    playbook = _write(tmp_path, """
- hosts: localhost
  gather_facts: false
  vars: {names: [conf]}
  roles: [a]
""", {
        "roles/a/tasks/main.yml": """
- template:
    src: "{{ playbook_dir }}/{{ item }}.j2"
    dest: %s/out-{{ item }}
  loop: "{{ names }}"
""" % str(tmp_path),
        "roles/a/templates/conf.j2": "unrelated",
        "conf.j2": "value={{ 1 + 1 }}",
    })
    # Baking the playbook dir itself would embed vault files and keys, and the role's tree is unrelated.
    _src, info = compile_playbook(str(playbook))
    assert [task["reason"] for task in info["fallback_tasks"]] == [
        "dynamic baked src not resolvable at compile time: %s/{{ item }}.j2" % tmp_path]


def test_absolute_dynamic_src_bakes_only_matching_files_inside_the_playbook_dir(tmp_path):
    from ansiroll import loader

    pb = tmp_path / "pb"
    (pb / ".git").mkdir(parents=True)
    (pb / "conf.j2").write_text("conf")
    (pb / "notes.txt").write_text("other")
    (pb / ".vault.j2").write_text("secret")
    (pb / ".git" / "x.j2").write_text("object")
    (tmp_path / "outside.j2").write_text("outside")
    (pb / "link.j2").symlink_to(tmp_path / "outside.j2")
    (pb / "nested").mkdir()
    (pb / "nested" / "sub.j2").write_text("sub")
    # The static directory must lie below the playbook dir, which would otherwise expose the whole tree.
    assert not loader._bake_absolute_tree({}, str(pb) + "/{{ item }}.j2", str(pb), True)
    (pb / ".secrets").mkdir()
    (pb / ".secrets" / "password").write_text("hunter2")
    tpl = pb / "templates"
    (tpl / "real").mkdir(parents=True)
    (tpl / "conf.j2").write_text("conf")
    (tpl / "real" / "sub.j2").write_text("sub")
    (tpl / "alias").symlink_to(tpl / "real")
    (tpl / "loop").symlink_to(tpl)
    (tpl / "private.j2").symlink_to(pb / ".secrets" / "password")
    (tpl / "escape.j2").symlink_to(tmp_path / "outside.j2")
    (tpl / ".hidden.j2").write_text("hidden")
    node = {}
    assert loader._bake_absolute_tree(node, str(tpl) + "/{{ item }}.j2", str(pb), True)
    assert node["_baked"] == {
        str(tpl / "alias" / "sub.j2"): "sub", str(tpl / "conf.j2"): "conf", str(tpl / "real" / "sub.j2"): "sub"}
    assert node["_baked_meta"][str(tpl / "conf.j2")]["fullpath"] == str(tpl / "conf.j2")
    assert not loader._bake_absolute_tree({}, str(pb) + "/.secrets/{{ item }}", str(pb), False)


def test_absolute_dynamic_src_tree_over_the_size_limit_is_not_baked(tmp_path, monkeypatch):
    from ansiroll import loader

    monkeypatch.setattr(loader, "_ABSOLUTE_TREE_LIMIT", 10)
    tree = tmp_path / "big"
    tree.mkdir()
    (tree / "a.j2").write_text("x" * 20)
    node = {}
    assert not loader._bake_absolute_tree(node, str(tree) + "/{{ item }}.j2", str(tmp_path), False)
    assert "_baked" not in node


def test_playbook_dir_inside_a_larger_expression_falls_back(tmp_path):
    dest = tmp_path / "rendered.txt"
    playbook = _write(tmp_path, """
- hosts: localhost
  gather_facts: false
  roles: [a]
""", {
        "roles/a/tasks/main.yml": """
- template:
    src: "{{ playbook_dir ~ '/roles/b/templates/' ~ name }}.j2"
    dest: %s
""" % json.dumps(str(dest)),
        "roles/a/defaults/main.yml": "name: conf\n",
        "roles/a/templates/conf.j2": "wrong role",
        "roles/b/templates/conf.j2": "value={{ 1 + 1 }}",
    })
    plays, _ = parse_playbook(str(playbook))
    task = next(t for block in plays[0]["tasks"] for t in block.get("block", [])
                if t.get("action", "").split(".")[-1] == "template")
    assert task["fallback"] is True
    assert "_baked" not in task
    expected = _ansible(playbook, tmp_path)
    assert dest.read_text() == "value=2"
    dest.unlink()
    assert _ansible(playbook, tmp_path, strategy="ansiroll.core.ansiroll") == expected
    assert dest.read_text() == "value=2"


def test_dynamic_src_naming_playbook_dir_outside_jinja_bakes_role_tree(tmp_path):
    dest = tmp_path / "rendered.txt"
    playbook = _write(tmp_path, """
- hosts: localhost
  gather_facts: false
  roles: [a]
""", {
        "roles/a/tasks/main.yml": """
- template:
    src: "my_playbook_dir/{{ name }}.j2"
    dest: %s
""" % json.dumps(str(dest)),
        "roles/a/defaults/main.yml": "name: conf\n",
        "roles/a/templates/my_playbook_dir/conf.j2": "value={{ 1 + 1 }}",
    })
    plays, _ = parse_playbook(str(playbook))
    task = next(t for block in plays[0]["tasks"] for t in block.get("block", [])
                if t.get("action", "").split(".")[-1] == "template")
    assert not task.get("fallback")
    assert "my_playbook_dir/conf.j2" in task["_baked"]
    _ansiroll(playbook, tmp_path)
    assert dest.read_text() == "value=2"


def test_playbook_dir_attribute_of_another_var_bakes_role_tree(tmp_path):
    dest = tmp_path / "rendered.txt"
    playbook = _write(tmp_path, """
- hosts: localhost
  gather_facts: false
  roles: [a]
""", {
        "roles/a/tasks/main.yml": """
- template:
    src: "services/{{ svc.playbook_dir }}/{{ svc.name }}.j2"
    dest: %s
""" % json.dumps(str(dest)),
        "roles/a/defaults/main.yml": "svc: {playbook_dir: app, name: conf}\n",
        "roles/a/templates/services/app/conf.j2": "value={{ 1 + 1 }}",
    })
    plays, _ = parse_playbook(str(playbook))
    task = next(t for block in plays[0]["tasks"] for t in block.get("block", [])
                if t.get("action", "").split(".")[-1] == "template")
    assert not task.get("fallback")
    assert "services/app/conf.j2" in task["_baked"]
    _ansiroll(playbook, tmp_path)
    assert dest.read_text() == "value=2"


def _role_template_task(tmp_path, src, files):
    dest = tmp_path / "rendered.txt"
    playbook = _write(tmp_path, """
- hosts: localhost
  gather_facts: false
  roles: [a]
""", dict({
        "roles/a/tasks/main.yml": """
- template:
    src: %s
    dest: %s
""" % (json.dumps(src), json.dumps(str(dest))),
        "roles/a/defaults/main.yml": "name: conf\nmy_abs_dir: %s\n" % json.dumps(str(tmp_path / "abs")),
        "roles/a/templates/other.j2": "unused",
    }, **files))
    plays, _ = parse_playbook(str(playbook))
    task = next(t for block in plays[0]["tasks"] for t in block.get("block", [])
                if t.get("action", "").split(".")[-1] == "template")
    return playbook, dest, task


def test_dynamic_src_starting_with_a_jinja_dir_falls_back(tmp_path):
    playbook, dest, task = _role_template_task(tmp_path, "{{ my_abs_dir }}/{{ name }}.j2", {
        "abs/conf.j2": "value={{ 1 + 1 }}",
        "roles/a/templates/conf.j2": "value={{ 1 + 1 }}",
    })
    assert task["fallback"] is True
    assert "_baked" not in task
    expected = _ansible(playbook, tmp_path)
    assert dest.read_text() == "value=2"
    dest.unlink()
    assert _ansible(playbook, tmp_path, strategy="ansiroll.core.ansiroll") == expected
    assert dest.read_text() == "value=2"


def test_dynamic_role_path_src_is_baked_under_its_absolute_path(tmp_path):
    playbook, dest, task = _role_template_task(tmp_path, "{{ role_path }}/templates/{{ name }}.j2", {
        "roles/a/templates/conf.j2": "value={{ 1 + 1 }}",
    })
    assert not task.get("fallback")
    assert str(tmp_path / "roles/a/templates/conf.j2") in task["_baked"]
    expected = _ansible(playbook, tmp_path)
    dest.unlink()
    assert _ansiroll(playbook, tmp_path) == expected
    assert dest.read_text() == "value=2"


def test_role_path_src_is_resolved_at_compile_time(tmp_path):
    playbook, dest, task = _role_template_task(tmp_path, "{{ role_path }}/templates/conf.j2", {
        "roles/a/templates/conf.j2": "value={{ 1 + 1 }}",
    })
    assert not task.get("fallback")
    _ansiroll(playbook, tmp_path)
    assert dest.read_text() == "value=2"


@pytest.mark.parametrize("src, path", [
    ("{{ name }}.j2", "templates/conf.j2"),
    ("sub/{{ name }}.j2", "sub/conf.j2"),
    ("sub/{{ name }}.j2", "roles/a/tasks/sub/conf.j2"),
    ("x{{ name }}/app.j2", "roles/a/templates/xconf/app.j2"),
])
def test_dynamic_role_src_bakes_the_whole_search_path(tmp_path, src, path):
    playbook, dest, task = _role_template_task(tmp_path, src, {path: "value={{ 1 + 1 }}"})
    assert not task.get("fallback")
    expected = _ansible(playbook, tmp_path)
    assert dest.read_text() == "value=2"
    dest.unlink()
    assert _ansiroll(playbook, tmp_path) == expected
    assert dest.read_text() == "value=2"


def test_dynamic_src_with_a_parent_dir_prefix_falls_back(tmp_path):
    _, _, task = _role_template_task(tmp_path, "../{{ name }}.j2", {"roles/a/conf.j2": "value={{ 1 + 1 }}"})
    assert task["fallback"] is True
    assert "_baked" not in task


def test_dynamic_src_does_not_bake_a_playbook_dir_named_templates(tmp_path):
    _, _, task = _role_template_task(tmp_path / "templates", "{{ name }}.j2", {
        "roles/a/templates/conf.j2": "value={{ 1 + 1 }}",
    })
    assert sorted(task["_baked"]) == ["conf.j2", "other.j2"]


def test_dynamic_src_without_prefix_bakes_only_the_action_subdir(tmp_path):
    _, _, task = _role_template_task(tmp_path, "{{ name }}.j2", {
        "roles/a/templates/conf.j2": "value={{ 1 + 1 }}",
        "roles/a/files/blob.bin": "binary",
    })
    assert sorted(task["_baked"]) == ["conf.j2", "other.j2"]


def test_dynamic_src_does_not_bake_a_file_shadowed_by_an_unbaked_dir(tmp_path):
    playbook, dest, task = _role_template_task(tmp_path, "{{ name }}.j2", {
        "roles/a/conf.j2": "role root",
        "templates/conf.j2": "playbook templates",
    })
    assert "playbook templates" not in task["_baked"].values()
    _ansible(playbook, tmp_path)
    assert dest.read_text() == "role root"


def test_dynamic_src_template_fullpath_names_the_baked_file(tmp_path):
    playbook, dest, task = _role_template_task(tmp_path, "{{ name }}.j2", {
        "roles/a/templates/conf.j2": "{{ template_fullpath }}",
    })
    expected = _ansible(playbook, tmp_path)
    assert dest.read_text() == str(tmp_path / "roles/a/templates/conf.j2")
    dest.unlink()
    assert _ansiroll(playbook, tmp_path) == expected
    assert dest.read_text() == str(tmp_path / "roles/a/templates/conf.j2")


def test_include_key_in_role_defaults_is_data(tmp_path):
    playbook = _write(tmp_path, """
- hosts: localhost
  gather_facts: false
  roles: [a]
""", {
        "roles/a/tasks/main.yml": "- debug: msg=\"{{ nginx | to_json }}\"\n",
        "roles/a/defaults/main.yml": "nginx:\n  include: conf.d/*.conf\n",
    })
    expected = _ansible(playbook, tmp_path)
    assert expected[0] == ['{"include": "conf.d/*.conf"}']
    assert _ansiroll(playbook, tmp_path) == expected


def test_imported_playbook_dir_is_absolute_for_a_relative_playbook_path(tmp_path, monkeypatch):
    _write(tmp_path, "- import_playbook: sub/inner.yml\n", {
        "sub/inner.yml": "- hosts: localhost\n  gather_facts: false\n  tasks: []\n",
    })
    monkeypatch.chdir(tmp_path)
    plays, _ = parse_playbook("play.yml")
    assert plays[0]["playbook_dir"] == str(tmp_path / "sub")


def test_imported_playbook_uses_its_own_playbook_dir(tmp_path):
    dest = tmp_path / "rendered.txt"
    playbook = _write(tmp_path, """
- import_playbook: sub/inner.yml
- hosts: localhost
  gather_facts: false
  tasks:
    - debug: msg="{{ playbook_dir }}"
""", {
        "sub/inner.yml": """
- hosts: localhost
  gather_facts: false
  tasks:
    - debug: msg="{{ playbook_dir }}"
    - template:
        src: "{{ playbook_dir }}/templates/t.j2"
        dest: %s
""" % json.dumps(str(dest)),
        "sub/templates/t.j2": "inner={{ 1 + 1 }}",
    })
    expected = _ansible(playbook, tmp_path)
    assert expected[0] == [str(tmp_path / "sub"), str(tmp_path)]
    assert dest.read_text() == "inner=2"
    dest.unlink()
    assert _ansiroll(playbook, tmp_path) == expected
    assert dest.read_text() == "inner=2"


def test_play_keywords_see_the_plays_own_playbook_dir(tmp_path):
    msgs, _recap = _assert_parity(tmp_path, """
- hosts: localhost
  gather_facts: false
  check_mode: "{{ playbook_dir.endswith('/sub') }}"
  tasks:
    - command: "true"
      register: outer
    - debug: msg="outer={{ outer.skipped | default(false) }}"
- import_playbook: sub/inner.yml
""", {
        "sub/inner.yml": """
- hosts: localhost
  gather_facts: false
  check_mode: "{{ playbook_dir.endswith('/sub') }}"
  tasks:
    - command: "true"
      register: inner
    - debug: msg="inner={{ inner.skipped | default(false) }}"
""",
    })
    assert msgs == ["outer=False", "inner=True"]


def test_playbook_dir_outranks_task_vars_and_set_fact(tmp_path):
    msgs, _recap = _assert_parity(tmp_path, """
- hosts: localhost
  gather_facts: false
  tasks:
    - debug: msg="task={{ playbook_dir != '/other' }}"
      vars: {playbook_dir: /other}
    - set_fact: {playbook_dir: /other}
    - debug: msg="fact={{ playbook_dir != '/other' }}"
    - block:
        - debug: msg="block={{ playbook_dir != '/other' }}"
      vars: {playbook_dir: /other}
""")
    assert msgs == ["task=True", "fact=True", "block=True"]


def test_vars_derived_from_playbook_dir_ignore_a_set_fact_override(tmp_path):
    msgs, _recap = _assert_parity(tmp_path, """
- hosts: localhost
  gather_facts: false
  vars:
    src_dir: "{{ playbook_dir }}/templates"
    chained: "{{ src_dir }}/x"
    cfg: {path: "{{ playbook_dir }}/cfg"}
  tasks:
    - set_fact: {playbook_dir: /other}
    - debug: msg="task={{ source_dir.startswith('/other') }}"
      vars: {source_dir: "{{ playbook_dir }}/templates"}
    - block:
        - debug: msg="block={{ block_dir.startswith('/other') }}"
      vars: {block_dir: "{{ playbook_dir }}/templates"}
    - debug: msg="play={{ chained.startswith('/other') }}"
    - debug: msg="container={{ cfg.path.startswith('/other') }}"
""")
    assert msgs == ["task=False", "block=False", "play=False", "container=False"]


def test_vars_derived_from_playbook_dir_ignore_an_override_in_the_same_mapping(tmp_path):
    msgs, _recap = _assert_parity(tmp_path, """
- hosts: localhost
  gather_facts: false
  tasks:
    - debug: msg="task={{ source_dir.startswith('/other') }}"
      vars: {playbook_dir: /other, source_dir: "{{ playbook_dir }}/templates"}
    - block:
        - debug: msg="block={{ block_dir.startswith('/other') }}"
      vars: {playbook_dir: /other, block_dir: "{{ playbook_dir }}/templates"}
""")
    assert msgs == ["task=False", "block=False"]


def test_frozen_vars_are_templated_once(tmp_path):
    path = _write(tmp_path, """
- hosts: localhost
  gather_facts: false
  vars:
    y: Y
    x: "{% raw %}{{ y }}{% endraw %}"
    z: "{{ y }}-z"
  tasks:
    - debug: msg="x={{ x }} z={{ z }}"
""")
    expected = _ansible(path, tmp_path)
    src, _ = compile_playbook(
        str(path), tree_shake=True, freeze_vars=["x", "z"]
    )
    script = tmp_path / "frozen.py"
    script.write_text(src)
    proc = subprocess.run(
        [sys.executable, str(script)],
        cwd=str(tmp_path), env=_env(), capture_output=True, text=True,
    )
    assert _summary(proc.stdout + "\n" + proc.stderr) == expected
    assert expected[0] == ["x={{ y }} z=Y-z"]


def test_ternary_regex_replace_and_keyword_booleans(tmp_path):
    msgs, _ = _assert_parity(tmp_path, r"""
- hosts: localhost
  gather_facts: false
  vars: {s_false: "false", s_no: "no", e: "", z: 0}
  tasks:
    - debug:
        msg: "{{ [s_false | ternary('T', 'F'), s_no | ternary('T', 'F'),
                 e | ternary('T', 'F'), z | ternary('T', 'F')] | join(',') }}"
    - debug: msg="{{ ['y' | bool, 't' | bool, 'yes' | bool] | join(',') }}"
    - debug:
        msg: "{{ 'Foo\nfoo' | regex_replace('^foo', 'X', ignorecase=true,
                                            multiline=true) }}"
    - debug: msg="{{ 'Foo foo' | regex_replace('foo', 'X', true) }}"
    - fail: msg=kw-y
      ignore_errors: "{{ 'y' }}"
    - fail: msg=kw-t
      ignore_errors: t
    - debug: msg=END
""")
    assert msgs[:4] == ["T,T,F,F", "False,False,True", "X\nX", "X X"]


@pytest.mark.skipif(MODERN_TEMPLATING, reason="legacy boolean-string conditionals")
@pytest.mark.parametrize("use_strategy", [False, True], ids=["standalone", "strategy"])
def test_legacy_boolean_strings_in_inline_conditions(tmp_path, use_strategy):
    messages, recap = _assert_parity(tmp_path, """
- hosts: localhost
  gather_facts: false
  tasks:
    - debug: {msg: accepted}
      when: "{{ 'true' }}"
    - debug: {msg: skipped}
      when: "{{ 'false' }}"
""", use_strategy=use_strategy)
    assert messages == ["accepted"]
    assert recap == ("1", "0", "0", "0", "1", "0", "0")


@pytest.mark.parametrize("native", [False, True], ids=["non-native", "native"])
@pytest.mark.parametrize("use_strategy", [False, True], ids=["standalone", "strategy"])
def test_bare_inline_string_finalization(tmp_path, monkeypatch, native, use_strategy):
    if MODERN_TEMPLATING and not native:
        pytest.skip("modern Core always uses native types")
    monkeypatch.setenv("ANSIBLE_JINJA2_NATIVE", str(native))
    legacy_native = native and not MODERN_TEMPLATING
    # The authored-newline cases exercise legacy native conversion. General
    # inline whitespace handling has its own coverage.
    source_newline = r"\n" if legacy_native else ""
    messages, _ = _assert_parity(tmp_path, r"""
- hosts: localhost
  gather_facts: false
  vars:
    numeric_text: '42'
  tasks:
    - set_fact:
        plain: "{{ '42' }}"
        from_var: "{{ numeric_text }}"
        number_with_newline: "{{ '42' }}NEWLINE"
        explicit: "{{ (42 | string) if true else '0' }}"
        explicit_with_newline: "{{ 42 | string }}NEWLINE"
        filtered_again: "{{ 42 | string | trim }}"
        encoded: "{{ 42 | to_json }}"
        plain_text: "{{ 'ordinary text' }}NEWLINE"
        leading_space: "{{ ' 42' }}"
        tuple_text: "{{ '(1, 2)' }}"
        quoted: >-
          {{ "'a' 'b'" }}

- hosts: localhost
  gather_facts: false
  tasks:
    - set_fact:
        alias: "{{ explicit }}"
    - debug:
        msg: "{{ [plain, from_var, number_with_newline, explicit, explicit_with_newline, filtered_again,
                  encoded, plain_text, leading_space, tuple_text, quoted, alias] | to_json }}"
""".replace("NEWLINE", source_newline), use_strategy=use_strategy)
    number = 42 if legacy_native else "42"
    newline = "\n" if legacy_native else ""
    quoted = "'a' 'b'"
    if legacy_native:
        quoted = "'ab'" if Version(__version__) >= Version("2.14.1") else "ab"
    assert [json.loads(message) for message in messages] == [[
        number, number, number, "42", "42" + newline, number,
        "42", "ordinary text" + newline, " 42", [1, 2] if legacy_native else "(1, 2)", quoted, "42",
    ]]


@pytest.mark.skipif(MODERN_TEMPLATING, reason="modern Core does not convert string output")
@pytest.mark.parametrize("use_strategy", [False, True], ids=["standalone", "strategy"])
def test_bare_inline_string_markers_survive_registration(tmp_path, monkeypatch, use_strategy):
    monkeypatch.setenv("ANSIBLE_JINJA2_NATIVE", "True")
    messages, _ = _assert_parity(tmp_path, r"""
- hosts: localhost
  gather_facts: false
  vars:
    unsafe_number: !unsafe '42'
    unsafe_padded: !unsafe ' 42 '
    formatted_list: ["{{ 42 | string }}"]
  tasks:
    - debug:
        msg: "{{ formatted_list }}"
      register: rendered
    - set_fact:
        same_play: "{{ rendered.msg[0] }}"
        unsafe_formatted: "{{ unsafe_number | string }}"
        formatted_fact: "{{ 42 | string }}"
        unsafe_stored: "{{ unsafe_padded | string }}"
        converted_in_one_pass: "{{ unsafe_padded | string | trim }}"
      register: facts
    - set_fact:
        unsafe_kind: "{{ unsafe_formatted | type_debug }}"
        fact_kind: "{{ facts.ansible_facts.formatted_fact | type_debug }}"
        published_kind: "{{ formatted_fact | type_debug }}"
        unsafe_lines: "{{ unsafe_number | string }}\n"

- hosts: localhost
  gather_facts: false
  tasks:
    - set_fact:
        next_play: "{{ rendered.msg[0] }}"
        unsafe_alias: "{{ unsafe_formatted }}"
        fact_alias: "{{ facts.ansible_facts.formatted_fact }}"
        unsafe_line_alias: "{{ unsafe_lines }}"
        trimmed: "{{ unsafe_stored | trim }}"
        sliced: "{{ unsafe_stored[1:-1] }}"
        replaced: "{{ unsafe_stored | replace(' ', '') }}"
    - debug:
        msg: "{{ [same_play, next_play, unsafe_kind, unsafe_alias,
                  fact_kind, published_kind, fact_alias, unsafe_line_alias,
                  trimmed, sliced, replaced, converted_in_one_pass] | to_json }}"
""", use_strategy=use_strategy)
    version = Version(__version__)
    registered_value = 42 if version < Version("2.11") else "42"
    formatted_type = "AnsibleUnsafeText" if isinstance(registered_value, int) else "NativeJinjaUnsafeText"
    clean_fact_type = "NativeJinjaText" if version >= Version("2.12") else formatted_type
    retains_unsafe_type = version >= Version({14: "2.14.12", 15: "2.15.7", 16: "2.16.1"}.get(version.minor, "2.17"))
    transformed = "42" if retains_unsafe_type else 42
    assert json.loads(messages[-1]) == [
        registered_value, registered_value, formatted_type, registered_value,
        clean_fact_type, clean_fact_type, registered_value, "42\n" if retains_unsafe_type else 42,
        transformed, transformed, transformed, 42,
    ]


@pytest.mark.skipif(MODERN_TEMPLATING, reason="modern Core does not convert string output")
def test_bare_inline_string_marker_survives_censored_rescue_fact(tmp_path, monkeypatch):
    monkeypatch.setenv("ANSIBLE_JINJA2_NATIVE", "True")
    messages, _ = _assert_parity(tmp_path, """
- hosts: localhost
  gather_facts: false
  tasks:
    - block:
        - fail:
            msg: expected
      rescue:
        - set_fact:
            ansible_failed_result: "{{ 42 | string }}"
          no_log: true

- hosts: localhost
  gather_facts: false
  tasks:
    - set_fact:
        alias: "{{ ansible_failed_result }}"
    - debug:
        msg: "{{ [alias, alias | type_debug] | to_json }}"
""", use_strategy=True)
    assert [json.loads(message) for message in messages] == [["42", "NativeJinjaText"]]


@pytest.mark.skipif(MODERN_TEMPLATING, reason="modern Core does not convert string output")
@pytest.mark.parametrize("use_strategy", [False, True], ids=["standalone", "strategy"])
def test_bare_inline_string_marker_survives_include_registration(tmp_path, monkeypatch, use_strategy):
    monkeypatch.setenv("ANSIBLE_JINJA2_NATIVE", "True")
    messages, _ = _assert_parity(tmp_path, """
- hosts: localhost
  gather_facts: false
  tasks:
    - include_tasks: included.yml
      loop: "{{ [42 | string] }}"
      register: included

- hosts: localhost
  gather_facts: false
  tasks:
    - set_fact:
        alias: "{{ included.results[0].item }}"
    - debug:
        msg: "{{ [alias, alias | type_debug] | to_json }}"
""", {"included.yml": "- debug: {msg: included}\n"}, use_strategy=use_strategy)
    assert json.loads(messages[-1]) == ["42", "NativeJinjaText"]


@pytest.mark.skipif(MODERN_TEMPLATING, reason="modern Core does not convert string output")
def test_bare_inline_configured_string_filter(tmp_path, monkeypatch):
    monkeypatch.setenv("ANSIBLE_JINJA2_NATIVE", "True")
    monkeypatch.setenv("ANSIBLE_STRING_TYPE_FILTERS", "to_json,lower")
    messages, _ = _assert_parity(tmp_path, """
- hosts: localhost
  gather_facts: false
  tasks:
    - set_fact:
        protected: "{{ '42' | lower }}"
        converted: "{{ 42 | string }}"
    - debug:
        msg: "{{ [protected, converted] | to_json }}"
""")
    assert [json.loads(message) for message in messages] == [["42", 42]]


@pytest.mark.skipif(MODERN_TEMPLATING, reason="modern Core does not convert string output")
def test_bare_inline_keeps_lexer_failures_lazy_and_preserves_literal_braces(tmp_path, monkeypatch):
    monkeypatch.setenv("ANSIBLE_JINJA2_NATIVE", "True")
    path = _write(tmp_path, """
- hosts: localhost
  gather_facts: false
  tasks:
    - debug: {msg: skipped}
      vars:
        unused: "{{ 7@8 }} "
      when: false
    - debug:
        msg: "{{ '{{ 42 }}' }}"
""")
    assert _ansiroll(path, tmp_path) == (["{{ 42 }}"], ("1", "0", "0", "0", "1", "0", "0"))


@pytest.mark.skipif(MODERN_TEMPLATING, reason="modern Core does not convert string output")
def test_bare_inline_assertion_uses_configured_string_filter(tmp_path, monkeypatch):
    monkeypatch.setenv("ANSIBLE_JINJA2_NATIVE", "True")
    monkeypatch.setenv("ANSIBLE_STRING_TYPE_FILTERS", "int")
    path = _write(tmp_path, """
- hosts: localhost
  gather_facts: false
  tasks:
    - assert:
        that: "{{ [42 | int == '42'] }}"
""")
    assert _ansiroll(path, tmp_path)[1] == _ansible(path, tmp_path)[1] == ("1", "0", "0", "0", "0", "0", "0")


@pytest.mark.skipif(MODERN_TEMPLATING, reason="modern Core does not convert string output")
def test_bare_inline_compiler_uses_each_plays_native_config():
    from ansiroll.compiler import _specialize_accelerators, _tree_shake_plays

    plays = [
        {
            "controller_config": {"DEFAULT_JINJA2_NATIVE": native},
            "tasks": [
                {"when": ["numeric == '42'"]},
                {"action": "ansible.builtin.stat", "accelerator": "dynamic", "args": {"path": "{{ numeric }}"}},
            ],
        }
        for native in (False, True)
    ]
    fixed = {"numeric": "{{ '42' }}"}
    _tree_shake_plays(plays, fixed, {"removed_nodes": 0, "simplified_conditions": 0})
    assert [len(play["tasks"]) for play in plays] == [2, 1]
    assert _specialize_accelerators(plays, fixed) == 1
    assert [play["tasks"][-1]["accelerator"] for play in plays] == ["always", "dynamic"]


@pytest.mark.skipif(MODERN_TEMPLATING, reason="modern Core does not convert string output")
def test_bare_inline_freeze_declines_unserializable_literals(tmp_path, monkeypatch):
    monkeypatch.setenv("ANSIBLE_JINJA2_NATIVE", "True")
    path = _write(tmp_path, '''
- hosts: localhost
  gather_facts: false
  vars:
    payload: >-
      {{ "b'abc'" }}
  tasks:
    - debug: {msg: "{{ payload | type_debug }}"}
''')
    with pytest.raises(ValueError, match="rendered type cannot be embedded"):
        compile_playbook(str(path), freeze_vars=["payload"])


@pytest.mark.skipif(MODERN_TEMPLATING, reason="modern Core does not convert string output")
def test_bare_inline_typed_fact_keys_cross_strategy_plays(tmp_path, monkeypatch):
    monkeypatch.setenv("ANSIBLE_JINJA2_NATIVE", "True")
    path = _write(tmp_path, """
- hosts: localhost
  gather_facts: false
  tasks:
    - set_fact:
        saved: >-
          {{ "{(1, 2): 'value'}" }}
- hosts: localhost
  gather_facts: false
  tasks:
    - assert:
        that: saved[(1, 2)] == 'value'
""")
    assert _ansible(path, tmp_path, strategy="ansiroll.core.ansiroll")[1] == ("2", "0", "0", "0", "0", "0", "0")


@pytest.mark.skipif(MODERN_TEMPLATING, reason="modern Core does not convert string output")
@pytest.mark.parametrize(("first", "second"), [
    ("{'a': True}", "{'a': 1}"),
    ("{(42 | string): 'value'}", "{'42': 'value'}"),
])
def test_bare_inline_cross_play_freeze_compares_types(tmp_path, monkeypatch, first, second):
    monkeypatch.setenv("ANSIBLE_JINJA2_NATIVE", "True")
    path = _write(tmp_path, """
- hosts: localhost
  gather_facts: false
  vars:
    value: "{{ FIRST_VALUE }}"
  tasks:
    - debug: {var: value}
- hosts: localhost
  gather_facts: false
  vars:
    value: "{{ SECOND_VALUE }}"
  tasks:
    - debug: {var: value}
""".replace("FIRST_VALUE", first).replace("SECOND_VALUE", second))
    with pytest.raises(ValueError, match="conflicting values"):
        compile_playbook(str(path), freeze_vars=["value"])


@pytest.mark.skipif(MODERN_TEMPLATING, reason="modern Core does not convert string output")
def test_bare_inline_complex_keys_and_bytes_survive_native_strategy_plays(tmp_path, monkeypatch):
    monkeypatch.setenv("ANSIBLE_JINJA2_NATIVE", "True")
    path = _write(tmp_path, """
- hosts: localhost
  gather_facts: false
  tasks:
    - set_fact:
        mapping: >-
          {{ "{1j: 42}" }}
        ellipsis_mapping: >-
          {{ "{...: 1}" }}
        payload: >-
          {{ "b'abc'" }}
        marked: "{{ {(42 | string): 'value'} }}"
        formatted_key: "{{ {('{{ sample }}' | string): 'value'} }}"
- hosts: localhost
  gather_facts: false
  tasks:
    - assert:
        that:
          - mapping.keys() | list | first | type_debug == 'complex'
          - mapping.values() | list | first == 42
          - ellipsis_mapping.keys() | list | first | type_debug == 'ellipsis'
          - ellipsis_mapping.values() | list | first == 1
          - payload | type_debug == 'bytes'
          - marked.keys() | list | first | type_debug == 'NativeJinjaText'
          - formatted_key.keys() | list | first | type_debug == 'NativeJinjaText'
""")
    assert _ansible(path, tmp_path, strategy="ansiroll.core.ansiroll")[1] == ("2", "0", "0", "0", "0", "0", "0")


@pytest.mark.skipif(MODERN_TEMPLATING, reason="modern Core does not convert string output")
def test_bare_inline_typed_fact_keys_in_standalone_json(tmp_path, monkeypatch):
    monkeypatch.setenv("ANSIBLE_JINJA2_NATIVE", "True")
    path = _write(tmp_path, """
- hosts: localhost
  gather_facts: false
  tasks:
    - set_fact:
        saved: >-
          {{ "{(1, 2): 'value'}" }}
    - assert:
        that: saved[(1, 2)] == 'value'
""")
    source, _ = compile_playbook(str(path))
    script = tmp_path / "typed.py"
    script.write_text(source)
    proc = subprocess.run(
        [sys.executable, str(script)], cwd=tmp_path, env={**_env(), "ANSIROLL_RAW": "1"},
        capture_output=True, text=True, timeout=120,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr


@pytest.mark.skipif(MODERN_TEMPLATING, reason="modern Core does not convert string output")
def test_bare_inline_native_values_reach_delegated_template(tmp_path, monkeypatch):
    monkeypatch.setenv("ANSIBLE_JINJA2_NATIVE", "True")
    path = _write(tmp_path, """
- hosts: localhost
  gather_facts: false
  tasks:
    - set_fact:
        saved: "{{ 42 | string }}"
        payload: >-
          {{ "b'abc'" }}
        typed_keys: >-
          {{ "{1: 'int', '1': 'str'}" }}
    - template:
        src: kind.j2
        dest: "{{ playbook_dir }}/kind"
      delegate_to: localhost
    - block:
        - template:
            src: alias.j2
            dest: "{{ playbook_dir }}/alias"
          delegate_to: localhost
      vars:
        alias: "{{ saved }}"
        data_alias: "{{ payload }}"
""", {"kind.j2": "{{ saved | type_debug }},{{ payload | type_debug }},{{ typed_keys[1] }},{{ typed_keys['1'] }}\n",
      "alias.j2": "{{ alias | type_debug }},{{ data_alias | type_debug }}\n"})
    _ansible(path, tmp_path, strategy="ansiroll.core.ansiroll")
    assert (tmp_path / "kind").read_text().strip() == "NativeJinjaText,bytes,int,str"
    assert (tmp_path / "alias").read_text().strip() == "NativeJinjaText,bytes"


@pytest.mark.skipif(MODERN_TEMPLATING, reason="modern Core does not convert string output")
@pytest.mark.parametrize("use_strategy", [False, True], ids=["standalone", "strategy"])
def test_bare_inline_authored_fact_members_stay_templatable(tmp_path, monkeypatch, use_strategy):
    monkeypatch.setenv("ANSIBLE_JINJA2_NATIVE", "True")
    messages, _ = _assert_parity(tmp_path, """
- hosts: localhost
  gather_facts: false
  vars:
    sample: authored-value
    literal_data: !unsafe "{'key': '{{ sample }}'}"
  tasks:
    - set_fact:
        saved: >-
          {{ "{'key': '{{ sample }}'}" }}
    - set_fact:
        untrusted: "{{ literal_data }}"
    - debug:
        msg: "{{ saved.key }}"
    - debug:
        msg: "{{ untrusted.key }}"
""", use_strategy=use_strategy)
    assert messages == ["authored-value", "{{ sample }}"]


@pytest.mark.skipif(MODERN_TEMPLATING, reason="modern Core does not convert string output")
def test_bare_inline_formatted_authored_fact_resolves_in_next_play(tmp_path, monkeypatch):
    monkeypatch.setenv("ANSIBLE_JINJA2_NATIVE", "True")
    messages, _ = _assert_parity(tmp_path, """
- hosts: localhost
  gather_facts: false
  vars:
    literal_data: !unsafe '{{ sample }}'
  tasks:
    - set_fact:
        authored: "{{ '{{ sample }}' | string }}"
        untrusted: "{{ literal_data | string }}"
- hosts: localhost
  gather_facts: false
  vars:
    sample: authored-value
  tasks:
    - debug: {msg: "{{ authored }}"}
    - debug: {msg: "{{ untrusted }}"}
""", use_strategy=True)
    assert messages == ["authored-value", "{{ sample }}"]


@pytest.mark.skipif(MODERN_TEMPLATING, reason="modern Core does not convert string output")
def test_bare_inline_censored_register_wraps_native_mapping_keys(tmp_path, monkeypatch):
    from ansiroll.loader import _core_version

    if _core_version() < (2, 11):
        pytest.skip("Core 2.10 wraps formatted keys as ordinary unsafe text")
    monkeypatch.setenv("ANSIBLE_JINJA2_NATIVE", "True")
    messages, _ = _assert_parity(tmp_path, """
- hosts: localhost
  gather_facts: false
  tasks:
    - debug: {msg: "{{ {(42 | string): 'fixture'} }}"}
      register: saved
      no_log: true
- hosts: localhost
  gather_facts: false
  tasks:
    - debug: {msg: "{{ saved.msg.keys() | list | first | type_debug }}"}
""", use_strategy=True)
    assert messages == ["NativeJinjaUnsafeText"]


@pytest.mark.skipif(MODERN_TEMPLATING, reason="modern Core does not convert string output")
def test_bare_inline_native_text_retains_input_provenance(tmp_path, monkeypatch):
    monkeypatch.setenv("ANSIBLE_JINJA2_NATIVE", "True")
    _assert_parity(tmp_path, """
- hosts: localhost
  gather_facts: false
  vars:
    unsafe_yes: !unsafe 'yes'
  tasks:
    - set_fact:
        marked: "{{ unsafe_yes and (42 | string) }}"
        clean: "{{ 42 | string }}"
    - debug:
        msg: "{{ [marked | type_debug, clean | type_debug] | to_json }}"
""")


@pytest.mark.skipif(MODERN_TEMPLATING, reason="modern Core does not convert string output")
def test_bare_inline_frozen_string_filter(tmp_path, monkeypatch):
    monkeypatch.setenv("ANSIBLE_JINJA2_NATIVE", "True")
    path = _write(tmp_path, """
- hosts: localhost
  gather_facts: false
  vars:
    formatted: "{{ 42 | string }}"
  tasks:
    - set_fact:
        alias: "{{ formatted }}"
    - debug:
        msg: "{{ alias | to_json }}"
""")
    expected = _ansible(path, tmp_path)
    source, _ = compile_playbook(str(path), freeze_vars=["formatted"])
    script = tmp_path / "frozen.py"
    script.write_text(source)
    proc = subprocess.run(
        [sys.executable, str(script)], cwd=tmp_path, env=_env(),
        capture_output=True, text=True, timeout=120,
    )
    assert _summary(proc.stdout, proc.stderr) == expected
    assert expected[0] == ['"42"']


@pytest.mark.parametrize("native", [False, True], ids=["non-native", "native"])
@pytest.mark.parametrize("use_strategy", [False, True], ids=["standalone", "strategy"])
def test_bare_inline_range_finalization(tmp_path, monkeypatch, native, use_strategy):
    if MODERN_TEMPLATING and not native:
        pytest.skip("modern Core always uses native types")
    monkeypatch.setenv("ANSIBLE_JINJA2_NATIVE", str(native))
    messages, recap = _assert_parity(tmp_path, """
- hosts: localhost
  gather_facts: false
  tasks:
    - debug:
        msg: "{{ item | to_json }}"
      loop: "{{ range(1, 5, 2) }}"
      ignore_errors: true
    - debug:
        msg: "{{ item | to_json }}"
      loop: "{{ range(2) | list }}"
    - debug:
        msg: "{{ range(2) | type_debug }}"
""", use_strategy=use_strategy)
    assert messages == (["0", "1", "range"] if MODERN_TEMPLATING else ["1", "3", "0", "1", "range"])
    assert recap[-1] == ("1" if MODERN_TEMPLATING else "0")


def test_lazy_container_operations_resolve_nested_values_once(tmp_path):
    msgs, _ = _assert_parity(tmp_path, """
- hosts: localhost
  gather_facts: false
  vars:
    base: 2
    alias: "{{ base }}"
    mapping: {k: "{{ alias }}"}
    nested: {m: {k: "{{ alias }}"}}
    items_: ["{{ alias }}", "tail"]
  tasks:
    - debug:
        msg: >-
          {{ mapping | combine({'z': 1}) | to_json }} /
          {{ dict(mapping).k }} /
          {{ (nested | combine({'m': {'z': 1}}, recursive=true)).m.k }}
    - debug:
        msg: >-
          {{ (items_ + ['x']) | to_json }} /
          {{ (['x'] + items_) | to_json }} /
          {{ (items_ * 2) | to_json }} /
          {{ items_ | reverse | list | to_json }} /
          {{ 2 in items_ }}
    - debug:
        msg: "{{ [mapping | type_debug, items_ | type_debug] | join(',') }}"
""")
    assert msgs[-1] == "dict,list"
    native = MODERN_TEMPLATING or C.DEFAULT_JINJA2_NATIVE
    encoded = '2' if native else '"2"'
    assert msgs[0] == '{"k": %s, "z": 1} / 2 / 2' % encoded
    assert msgs[1].endswith("/ " + str(native))


@pytest.mark.parametrize("use_strategy", [False, True], ids=["standalone", "strategy"])
def test_unsafe_role_group_loop_and_argument_values_remain_literal(tmp_path, use_strategy):
    msgs, _ = _assert_parity(tmp_path, """
- hosts: localhost
  gather_facts: false
  vars: {sentinel: rendered}
  roles: [{role: r, param_value: !unsafe "{{ sentinel }}"}]
  tasks:
    - debug: msg="{{ from_group }}/{{ group_mapping.k }}"
    - debug: {msg: !unsafe "{{ sentinel }}"}
    - debug: msg="{{ item }}"
      loop: [!unsafe "{{ sentinel }}"]
    - set_fact: {fact_value: !unsafe "{{ sentinel }}"}
    - debug: msg="{{ fact_value }}/{{ fact_value | type_debug }}"
""", {
        "roles/r/defaults/main.yml": """
default_value: !unsafe "{{ sentinel }}"
default_mapping: {k: !unsafe "{{ sentinel }}"}
""",
        "roles/r/vars/main.yml": 'role_value: !unsafe "{{ sentinel }}"\n',
        "roles/r/tasks/main.yml": """
- debug: msg="{{ default_value }}/{{ default_mapping.k }}/{{ role_value }}/{{ param_value }}"
""",
        "group_vars/all.yml": """
from_group: !unsafe "{{ sentinel }}"
group_mapping: {k: !unsafe "{{ sentinel }}"}
""",
    }, use_strategy=use_strategy)
    assert msgs == [
        "{{ sentinel }}/{{ sentinel }}/{{ sentinel }}/{{ sentinel }}",
        "{{ sentinel }}/{{ sentinel }}",
        "{{ sentinel }}",
        "{{ sentinel }}",
        "{{ sentinel }}/" + ("str" if MODERN_TEMPLATING else "AnsibleUnsafeText"),
    ]


def test_inherited_conditions_are_evaluated_at_each_task(tmp_path):
    msgs, recap = _assert_parity(tmp_path, """
- hosts: localhost
  gather_facts: false
  vars: {enabled: false}
  tasks:
    - block:
        - debug: msg=uses_task_vars
          vars: {enabled: true}
        - debug: msg=uses_play_vars
      when: enabled
    - block:
        - debug: msg=one
        - debug: msg=two
      when: missing_block
      ignore_errors: true
    - include_tasks: included.yml
      when: missing_include
      ignore_errors: true
    - include_role: {name: r}
      when: missing_role
      ignore_errors: true
    - import_tasks: included.yml
      when: missing_import
      ignore_errors: true
    - block:
        - debug: msg=body
      rescue:
        - debug: msg=rescue
      always:
        - debug: msg=always
      when: missing_rescue
    - debug: msg=unreachable
""", {
        "included.yml": "- debug: msg=included\n",
        "roles/r/tasks/main.yml": "- debug: msg=role\n",
    })
    assert msgs == ["uses_task_vars"]
    assert recap == ("6", "0", "0", "2", "1", "1", "5")


@pytest.mark.parametrize(("action", "use_strategy"), [
    ("include_tasks: child.yml", False),
    ("include_role: {name: child}", False),
    ("include_tasks: child.yml", True),
], ids=["standalone-tasks", "standalone-role", "strategy-tasks"])
@pytest.mark.parametrize(("items", "count"), [
    ("[]", 0),
    pytest.param("[first, second]", 2, marks=pytest.mark.skipif(
        Version(__version__) < Version("2.11"), reason="Ansible 2.10 register covered separately")),
], ids=["empty", "all-skipped"])
def test_skipped_include_loop_aggregate_failed_key(tmp_path, monkeypatch, action, use_strategy, items, count):
    if use_strategy:
        monkeypatch.setenv("ANSIROLL_NATIVE_ONLY", "1")
    child = "- debug: {msg: unexpected included body}\n"
    messages, recap = _assert_parity(tmp_path, """
- hosts: localhost
  gather_facts: false
  tasks:
    - ACTION
      loop: ITEMS
      when: false
      register: selected
- hosts: localhost
  gather_facts: false
  tasks:
    - debug:
        msg: >-
          {{ [selected.failed | default('absent'), selected.skipped, selected.changed,
              selected.results | length] | join('/') | lower }}
""".replace("ACTION", action).replace("ITEMS", items), {
        "child.yml": child,
        "roles/child/tasks/main.yml": child,
    }, use_strategy=use_strategy)
    failed = "false" if Version(__version__) >= Version("2.21") else "absent"
    assert messages == [f"{failed}/true/false/{count}"]
    assert recap == ("1", "0", "0", "0", "1", "0", "0")


@pytest.mark.parametrize("action", [
    "include_tasks: included.yml", "include_role: {name: r}",
], ids=["tasks", "role"])
@pytest.mark.parametrize("use_strategy", [False, True], ids=["standalone", "strategy"])
def test_dynamic_include_loop_resolution_reports_task_results(tmp_path, action, use_strategy):
    messages, recap = _assert_parity(tmp_path, """
- hosts: localhost
  gather_facts: false
  tasks:
    - name: undefined loop skipped
      ACTION
      loop: "{{ missing_loop }}"
      when: false
      register: skipped_loop
    - assert: {that: skipped_loop is skipped, quiet: true}
    - name: malformed loop fails despite the condition
      ACTION
      loop: "{{ 'scalar' }}"
      when: false
      ignore_errors: true
      register: malformed_loop
    - assert: {that: malformed_loop is failed, quiet: true}
    - name: undefined lookup loop ignored
      ACTION
      with_list: "{{ missing_loop }}"
      ignore_errors: true
    - block:
        - name: undefined loop rescued
          ACTION
          loop: "{{ missing_loop }}"
      rescue:
        - assert: {that: ansible_failed_result is failed, quiet: true}
      always:
        - debug: {msg: always ran}
    - name: empty loop skipped
      ACTION
      loop: []
""".replace("ACTION", action), {
        "included.yml": "- debug: {msg: unexpected included task}\n",
        "roles/r/tasks/main.yml": "- debug: {msg: unexpected included role}\n",
    }, use_strategy=use_strategy)
    assert messages == ["always ran"]
    assert recap == ("6", "0", "0", "0", "2", "1", "2")


@pytest.mark.parametrize("action", [
    "include_tasks: included.yml", "include_role: {name: r}",
], ids=["tasks", "role"])
def test_dynamic_include_when_uses_loop_item(tmp_path, action):
    messages, _ = _assert_parity(tmp_path, """
- hosts: localhost
  gather_facts: false
  tasks:
    - ACTION
      loop: [allowed, skipped]
      when: item == 'allowed'
    - ACTION
      loop: [first, second]
      loop_control:
        loop_var: candidate
        index_var: position
      when: position == 1
      vars:
        item: "{{ candidate }}"
    - ACTION
      loop: [skipped, also_skipped]
      when: item == 'allowed'
""".replace("ACTION", action), {
        "included.yml": '- debug: {msg: "{{ item }}"}\n',
        "roles/r/tasks/main.yml": '- debug: {msg: "{{ item }}"}\n',
    })
    assert messages == ["allowed", "second"]


@pytest.mark.parametrize(("action", "use_strategy"), [
    ("include_tasks: child.yml", False),
    ("include_role: {name: child}", False),
    ("include_tasks: child.yml", True),
], ids=["standalone-tasks", "standalone-role", "strategy-tasks"])
def test_mixed_include_loop_register_failed_keys(tmp_path, monkeypatch, action, use_strategy):
    if use_strategy:
        monkeypatch.setenv("ANSIROLL_NATIVE_ONLY", "1")
    child = '- debug: {msg: "ran {{ item }}"}\n'
    messages, recap = _assert_parity(tmp_path, """
- hosts: localhost
  gather_facts: false
  tasks:
    - ACTION
      loop: [first, filtered, last]
      when: item != 'filtered'
      register: selected
- hosts: localhost
  gather_facts: false
  tasks:
    - debug:
        msg: >-
          failed keys: {{ [selected.failed | default('absent'),
                           selected.results[0].failed | default('absent'),
                           selected.results[1].failed | default('absent'),
                           selected.results[2].failed | default('absent')] | join('/') | lower }}
""".replace("ACTION", action), {
        "child.yml": child,
        "roles/child/tasks/main.yml": child,
    }, use_strategy=use_strategy)
    failed = "false" if Version(__version__) >= Version("2.21") else "absent"
    assert messages == ["ran first", "ran last", "failed keys: " + "/".join([failed] * 4)]
    assert recap[3:5] == ("0", "0")


@pytest.mark.skipif(Version(__version__) < Version("2.11"),
                    reason="Ansible 2.10 omits the aggregate skipped flag for include loops")
def test_include_loop_registers_results_and_tallies_ignored_failures(tmp_path):
    messages, _ = _assert_parity(tmp_path, """
- hosts: localhost
  gather_facts: false
  tasks:
    - include_tasks: child.yml
      loop: [1, 2]
      when: false
      register: filtered
    - assert:
        quiet: true
        that:
          - filtered is skipped
          - filtered.results | length == 2
    - include_tasks: child.yml
      loop: [1, 2]
      when: missing_condition
      ignore_errors: true
      register: ignored
    - assert:
        quiet: true
        that:
          - ignored is failed
          - EXPECTED_RESULTS
    - include_tasks: child.yml
      loop: [first, second]
      loop_control:
        extended: "{{ enable_metadata }}"
      when: ansible_loop is undefined
      vars:
        enable_metadata: false
""".replace("EXPECTED_RESULTS", "ignored.results | length == 2" if MODERN_TEMPLATING
            else "ignored.results is undefined"), {"child.yml": '- debug: {msg: "{{ item }}"}\n'})
    assert messages == ["first", "second"]


def test_include_loop_does_not_run_bodies_after_a_later_unignored_error(tmp_path):
    messages, recap = _assert_parity(tmp_path, """
- hosts: localhost
  gather_facts: false
  tasks:
    - include_tasks: child.yml
      loop: [1, 2]
      when: item != 2 or missing_condition
""", {"child.yml": "- debug: {msg: unexpected body}\n"})
    assert messages == []
    assert recap[3] == "1"


@pytest.mark.skipif(not MODERN_TEMPLATING, reason="older cores discard the partial include results")
@pytest.mark.parametrize("section", ["rescue", "always"])
def test_include_loop_runs_selected_body_before_block_recovery(tmp_path, section):
    messages, _ = _assert_parity(tmp_path, """
- hosts: localhost
  gather_facts: false
  tasks:
    - block:
        - include_tasks: child.yml
          loop: [first, second]
          when: item == 'first' or missing_condition
      SECTION:
        - debug: {msg: recovered}
""".replace("SECTION", section), {"child.yml": '- debug: {msg: "{{ item }}"}\n'})
    assert messages == ["first", "recovered"]


@pytest.mark.skipif(not MODERN_TEMPLATING, reason="older cores discard partial include results")
def test_outer_rescue_drops_partial_include_bodies_but_keeps_handlers(tmp_path):
    messages, _ = _assert_parity(tmp_path, """
- hosts: localhost
  gather_facts: false
  tasks:
    - block:
        - block:
            - include_role: {name: role_probe}
              loop: [first, second]
              when: item == 'first' or missing_condition
      rescue:
        - command: /bin/true
          notify: included handler
""", {
        "roles/role_probe/tasks/main.yml": "- debug: {msg: unexpected body}\n",
        "roles/role_probe/handlers/main.yml": "- name: included handler\n  debug: {msg: handler ran}\n",
    })
    assert messages == ["handler ran"]


@pytest.mark.parametrize("action", [
    "include_tasks: included.yml", "include_role: {name: r}",
], ids=["tasks", "role"])
def test_include_loop_register_preserves_aggregate_skipped_key(tmp_path, action):
    messages, _ = _assert_parity(tmp_path, """
- hosts: localhost
  gather_facts: false
  tasks:
    - ACTION
      loop: [first, skip, last]
      when: item != 'skip'
      register: mixed
    - ACTION
      loop: [first, last]
      register: successful
    - debug:
        msg: "mixed skipped={{ mixed.skipped | default('missing') | lower }}"
    - debug:
        msg: "successful skipped={{ successful.skipped | default('missing') | lower }}"
""".replace("ACTION", action), {
        "included.yml": '- debug: {msg: "{{ item }}"}\n',
        "roles/r/tasks/main.yml": '- debug: {msg: "{{ item }}"}\n',
    })
    skipped = "false" if Version("2.11") <= Version(__version__) < Version("2.21") else "missing"
    assert messages == [
        "first", "last", "first", "last",
        f"mixed skipped={skipped}", f"successful skipped={skipped}",
    ]


@pytest.mark.skipif(Version(__version__) < Version("2.21"), reason="older cores merge loop metadata into item status")
def test_include_loop_keeps_failed_loop_var_separate_from_item_status(tmp_path):
    messages, _ = _assert_parity(tmp_path, """
- hosts: localhost
  gather_facts: false
  tasks:
    - include_tasks: child.yml
      loop: [allowed, skipped]
      loop_control: {loop_var: failed}
      when: failed == 'allowed'
      register: selected
    - assert:
        quiet: true
        that:
          - selected is succeeded
          - selected.results | map(attribute='failed') | list == ['allowed', 'skipped']
""", {"child.yml": '- debug: {msg: "{{ failed }}"}\n'})
    assert messages == ["allowed"]


def test_include_loop_validates_extended_metadata_options(tmp_path):
    allitems = Version(__version__) >= Version("2.14")
    option = ', extended_allitems: "f"' if allitems else ""
    condition = " and ansible_loop.allitems is undefined" if allitems else ""
    messages, _ = _assert_parity(tmp_path, """
- hosts: localhost
  gather_facts: false
  tasks:
    - include_tasks: child.yml
      loop: [unused]
      loop_control: {extended: "{{ missing_extended }}"}
      ignore_errors: true
    - include_tasks: child.yml
      loop: [selected]
      loop_control: {extended: "y"OPTION}
      when: ansible_loop.index0 == 0CONDITION
""".replace("OPTION", option).replace("CONDITION", condition),
                                 {"child.yml": '- debug: {msg: "{{ item }}"}\n'})
    assert messages == ["selected"]


@pytest.mark.skipif(Version(__version__) < Version("2.18"), reason="break_when requires ansible-core 2.18")
def test_include_loop_break_when_reads_registered_item_metadata(tmp_path):
    messages, _ = _assert_parity(tmp_path, """
- hosts: localhost
  gather_facts: false
  tasks:
    - include_tasks: child.yml
      loop: [first, second]
      loop_control:
        loop_var: entry
        break_when: selected.ansible_loop_var != 'entry'
      register: selected
""", {"child.yml": '- debug: {msg: "{{ entry }}"}\n'})
    assert messages == ["first", "second"]


@pytest.mark.skipif(Version(__version__) < Version("2.21"), reason="modern break_when result field")
def test_include_loop_register_records_evaluated_break_when(tmp_path):
    messages, _ = _assert_parity(tmp_path, """
- hosts: localhost
  gather_facts: false
  tasks:
    - include_tasks: child.yml
      loop: [first, second]
      loop_control:
        break_when: item == 'first'
      register: selected
    - assert:
        quiet: true
        that: selected.results[0].break_when_result is true
""", {"child.yml": '- debug: {msg: "{{ item }}"}\n'})
    assert messages == ["first"]


@pytest.mark.skipif(not Version("2.18") <= Version(__version__) < Version("2.21"),
                    reason="legacy break_when errors replace the loop result")
def test_include_loop_discards_selected_bodies_after_legacy_break_when_error(tmp_path):
    messages, _ = _assert_parity(tmp_path, """
- hosts: localhost
  gather_facts: false
  tasks:
    - include_tasks: child.yml
      loop: [first, second]
      loop_control:
        break_when: item == 'second' and missing_condition
      register: selected
      ignore_errors: true
    - assert:
        quiet: true
        that:
          - selected is failed
          - selected.results is undefined
    - debug: {msg: continued}
""", {"child.yml": "- debug: {msg: unexpected body}\n"})
    assert messages == ["continued"]


def test_include_loop_censors_no_log_item_values(tmp_path):
    path = _write(tmp_path, """
- hosts: localhost
  gather_facts: false
  tasks:
    - include_tasks: child.yml
      loop: [synthetic-private-item]
      when: false
      no_log: true
""", {"child.yml": "- debug: {msg: unexpected body}\n"})
    script = tmp_path / "compiled.py"
    script.write_text(compile_playbook(str(path))[0])
    result = subprocess.run([sys.executable, str(script)], cwd=tmp_path,
                            env=_env(), capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "synthetic-private-item" not in result.stdout + result.stderr


@pytest.mark.skipif(Version(__version__) < Version("2.11"),
                    reason="Ansible 2.10 omits the aggregate skipped flag for include loops")
def test_no_log_include_register_remains_available_in_next_strategy_play(tmp_path):
    messages, _ = _assert_parity(tmp_path, """
- hosts: localhost
  gather_facts: false
  tasks:
    - include_tasks: child.yml
      loop: [synthetic-private-item]
      when: false
      register: selected
      no_log: true
- hosts: localhost
  gather_facts: false
  tasks:
    - assert:
        quiet: true
        that: selected is skipped
""", {"child.yml": "- debug: {msg: unexpected body}\n"}, use_strategy=True)
    assert messages == []


@pytest.mark.skipif(Version(__version__) < Version("2.21"), reason="Core 2.21 separates include dispatch")
@pytest.mark.parametrize("use_strategy", [False, True], ids=["standalone", "strategy"])
def test_modern_include_registers_exclude_dispatch_fields(tmp_path, use_strategy, monkeypatch):
    monkeypatch.setenv("ANSIROLL_NATIVE_ONLY", "1")
    messages, _ = _assert_parity(tmp_path, """
- hosts: localhost
  gather_facts: false
  tasks:
    - include_tasks: child.yml
      register: task_single
      no_log: true
    - include_tasks: child.yml
      loop: [first, skipped, second]
      when: item != 'skipped'
      loop_control:
        break_when: "'include' in task_loop"
      register: task_loop
    - include_tasks: child.yml
      loop: [{include: payload}]
      loop_control: {loop_var: include}
      register: named_include
    - assert:
        quiet: true
        that:
          - "task_single == {'changed': false, 'failed': false}"
          - task_loop.results | length == 3
          - task_loop.results[1] is skipped
          - task_loop.results | selectattr('include', 'defined') | list | length == 0
          - task_loop.results | selectattr('include_args', 'defined') | list | length == 0
          - named_include.results[0].include.include == 'payload'
    - debug: {msg: "validated same-play results"}
- hosts: localhost
  gather_facts: false
  tasks:
    - assert:
        quiet: true
        that:
          - "task_single == {'changed': false, 'failed': false}"
          - "'include' not in task_loop.results[2]"
          - named_include.results[0].include.include == 'payload'
    - debug: {msg: "validated later-play results"}
""", {"child.yml": "- debug: {msg: task body}\n"}, use_strategy=use_strategy)
    assert messages == ["task body"] * 4 + ["validated same-play results", "validated later-play results"]


@pytest.mark.skipif(Version(__version__) < Version("2.21"), reason="Core 2.21 separates include dispatch")
def test_modern_role_include_registers_exclude_dispatch_fields(tmp_path):
    messages, _ = _assert_parity(tmp_path, """
- hosts: localhost
  gather_facts: false
  tasks:
    - include_role: {name: r}
      register: single
    - include_role: {name: r}
      loop: [first, second]
      register: multiple
    - assert:
        quiet: true
        that:
          - "single == {'changed': false, 'failed': false}"
          - multiple.results | selectattr('include', 'defined') | list | length == 0
          - multiple.results | selectattr('include_args', 'defined') | list | length == 0
    - debug: {msg: "validated role results"}
""", {"roles/r/tasks/main.yml": "- debug: {msg: role body}\n"})
    assert messages == ["role body"] * 3 + ["validated role results"]


@pytest.mark.skipif(Version(__version__) >= Version("2.21"), reason="legacy registered task filename")
def test_legacy_task_include_register_keeps_filename(tmp_path):
    messages, _ = _assert_parity(tmp_path, """
- hosts: localhost
  gather_facts: false
  tasks:
    - include_tasks: child.yml
      register: single
    - include_tasks: child.yml
      loop: [first, second]
      register: multiple
    - assert:
        quiet: true
        that:
          - single.include == 'child.yml'
          - multiple.results | map(attribute='include') | list == ['child.yml', 'child.yml']
    - debug: {msg: "validated legacy results"}
""", {"child.yml": "- debug: {msg: task body}\n"})
    assert messages == ["task body"] * 3 + ["validated legacy results"]


@pytest.mark.parametrize("use_strategy", [False, True])
@pytest.mark.parametrize("looped", [False, True])
def test_include_apply_vars_resolve_in_native_scope(tmp_path, use_strategy, looped):
    include = """
- hosts: localhost
  gather_facts: false
  vars: {flavor: outer}
  tasks:
    - include_tasks:
        file: child.yml
        apply:
          vars: {flavor: applied, chosen: '{{ flavor }}'}
"""
    if looped:
        include += "      loop: [one]\n"
    messages, _ = _assert_parity(tmp_path, include, {
        "child.yml": "- debug: {msg: '{{ chosen }}'}\n  vars: {flavor: child}\n",
    }, use_strategy=use_strategy)
    assert messages == ["outer" if MODERN_TEMPLATING and not looped else "child"]


@pytest.mark.skipif(not MODERN_TEMPLATING, reason="native keyword concatenation")
def test_include_apply_vars_concatenates_mapping_keys_in_check_mode(tmp_path):
    path = _write(tmp_path, """
- hosts: localhost
  gather_facts: false
  vars:
    mapping: {prod: true}
  tasks:
    - include_tasks:
        file: child.yml
        apply:
          vars:
            label: "{{ mapping.keys() }}-suffix"
""", {"child.yml": """
- debug:
    msg: "{{ label }}"
- file:
    path: "{{ playbook_dir }}/result"
    state: touch
  check_mode: >-
    {{ label == "['prod']-suffix" }}
"""})
    expected = _ansible(path, tmp_path, check=True)
    assert expected[0] == ["['prod']-suffix"]
    assert expected[1][3] == "0"
    assert not (tmp_path / "result").exists()
    assert _ansible(path, tmp_path, strategy="ansiroll.core.ansiroll", check=True) == expected
    assert not (tmp_path / "result").exists()


@pytest.mark.parametrize("use_strategy", [False, True])
@pytest.mark.parametrize("looped", [False, True])
def test_include_apply_vars_select_nested_filename_in_native_scope(tmp_path, use_strategy, looped):
    include = """
- hosts: localhost
  gather_facts: false
  vars: {flavor: outer}
  tasks:
    - include_tasks:
        file: entry.yml
        apply:
          vars: {flavor: applied, selected: '{{ flavor }}.yml'}
"""
    if looped:
        include += "      loop: [one]\n"
    messages, _ = _assert_parity(tmp_path, include, {
        "entry.yml": "- include_tasks: '{{ selected }}'\n",
        "outer.yml": "- debug: {msg: outer-filename}\n",
        "applied.yml": "- debug: {msg: applied-filename}\n",
    }, use_strategy=use_strategy)
    assert messages == ["outer-filename" if MODERN_TEMPLATING and not looped else "applied-filename"]


@pytest.mark.skipif(not MODERN_TEMPLATING, reason="modern Core prepares non-looped apply vars at inclusion")
def test_include_apply_runtime_binding_defers_nested_filename_expansion(tmp_path):
    playbook = """
- hosts: localhost
  gather_facts: false
  vars: {flavor: outer}
  tasks:
    - set_fact: {flavor: selected}
    - include_tasks:
        file: entry.yml
        apply:
          vars: {flavor: applied, selected_file: '{{ flavor }}.yml'}
"""
    files = {
        "entry.yml": "- include_tasks: '{{ selected_file }}'\n",
        "applied.yml": "- debug: {msg: wrong-filename}\n",
        "selected.yml": "- debug: {msg: selected-at-runtime}\n",
    }
    path = _write(tmp_path, playbook, files)
    _, manifest = compile_playbook(str(path))
    assert manifest["fallback_tasks"]
    messages, _ = _assert_parity(tmp_path, playbook, files, use_strategy=True)
    assert messages == ["selected-at-runtime"]


@pytest.mark.skipif(MODERN_TEMPLATING, reason="legacy Core uses unsafe string wrappers")
def test_hidden_register_and_fact_keep_unsafe_values_in_next_strategy_play(tmp_path):
    _assert_parity(tmp_path, """
- hosts: localhost
  gather_facts: false
  tasks:
    - debug: {msg: !unsafe '{{ 6 * 7 }}'}
      register: hidden
      no_log: true
    - set_fact:
        hidden_fact: {value: !unsafe '{{ 6 * 7 }}'}
      no_log: true
- hosts: localhost
  gather_facts: false
  vars:
    literal: !unsafe '{{ 6 * 7 }}'
  tasks:
    - assert:
        quiet: true
        that:
          - hidden.msg == literal
          - hidden_fact.value == literal
""", use_strategy=True)


@pytest.mark.skipif(not MODERN_TEMPLATING, reason="modern native tuple keys")
@pytest.mark.parametrize("no_log", [False, True])
@pytest.mark.parametrize(("item", "condition"), [
    ("{(1, 2): 'private'}", "selected.results[0].item[(1, 2)] == 'private'"),
    ("{1: 'int', '1': 'text'}", "selected.results[0].item[1] == 'int' and selected.results[0].item['1'] == 'text'"),
    ("{range(3): 'range'}", "selected.results[0].item[range(3)] == 'range'"),
])
def test_strategy_include_register_preserves_typed_mapping_keys_across_plays(tmp_path, no_log, item, condition):
    path = _write(tmp_path, """
- hosts: localhost
  gather_facts: false
  tasks:
    - include_tasks: child.yml
      loop: "{{ [%s] }}"
      when: false
      register: selected
      no_log: %s
- hosts: localhost
  gather_facts: false
  tasks:
    - assert:
        quiet: true
        that: %s
""" % (item, str(no_log).lower(), condition), {"child.yml": "- debug: {msg: unexpected body}\n"})
    messages, recap = _ansible(path, tmp_path, strategy="ansiroll.core.ansiroll")
    assert messages == []
    assert recap[3] == "0"
    assert recap[4] == "1"


@pytest.mark.skipif(MODERN_TEMPLATING, reason="requires legacy native literal conversion")
@pytest.mark.parametrize("no_log", [False, True])
def test_legacy_include_register_preserves_native_bytes(tmp_path, monkeypatch, no_log):
    monkeypatch.setenv("ANSIBLE_JINJA2_NATIVE", "True")
    path = _write(tmp_path, """
- hosts: localhost
  gather_facts: false
  tasks:
    - include_tasks: child.yml
      loop: "{{ [payload] }}"
      vars:
        payload: >-
          {{ "b'abc'" }}
      when: false
      register: selected
      no_log: NO_LOG
- hosts: localhost
  gather_facts: false
  tasks:
    - assert:
        quiet: true
        that: selected.results[0].item | type_debug == 'bytes'
""".replace("NO_LOG", str(no_log).lower()), {"child.yml": "- debug: {msg: unexpected body}\n"})
    messages, recap = _ansible(path, tmp_path, strategy="ansiroll.core.ansiroll")
    assert messages == []
    assert recap[3:5] == ("0", "1")


@pytest.mark.skipif(not MODERN_TEMPLATING, reason="modern native tuple keys")
def test_other_strategy_host_reads_tuple_keys_from_an_include_register(tmp_path):
    path = _write(tmp_path, """
- hosts: source
  gather_facts: false
  tasks:
    - include_tasks: child.yml
      loop: "{{ [{(1, 2): 'received'}] }}"
      when: false
      register: selected
      no_log: true
- hosts: observer
  gather_facts: false
  tasks:
    - debug:
        msg: "{{ hostvars['source'].selected.results[0].item[(1, 2)] }}"
    - debug:
        msg: "{{ hostvars['source'].scoped[1] }}"
""", {"child.yml": "- debug: {msg: unexpected body}\n",
          "host_vars/source.yml": "scoped: {1: '{{ inventory_hostname }}'}\n"})
    result = subprocess.run(ansible_playbook_command() + ["-i", "source,observer,", "-c", "local", str(path)],
                            cwd=tmp_path, env={**_env(), "ANSIBLE_STRATEGY": "ansiroll.core.ansiroll"},
                            capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stdout + result.stderr
    assert '"msg": "received"' in result.stdout
    assert '"msg": "source"' in result.stdout


def test_empty_ordinary_loop_skips_validation_of_extended_metadata(tmp_path):
    _, recap = _assert_parity(tmp_path, """
- hosts: localhost
  gather_facts: false
  tasks:
    - debug: {msg: unexpected}
      loop: []
      loop_control: {extended: "{{ undefined_extended }}"}
""")
    assert recap[4] == "1"


def test_undefined_and_false_loop_conditions(tmp_path):
    _assert_parity(tmp_path, """
- hosts: localhost
  gather_facts: false
  tasks:
    - debug: msg=unreachable
      loop: "{{ missing_loop }}"
      when: false
    - debug: msg=unreachable
      loop: ["{{ missing_item }}"]
      ignore_errors: true
    - debug: msg=unreachable
      loop: "{{ 'scalar' }}"
      when: false
      ignore_errors: true
    - debug: msg=unreachable
      loop: [1, 2]
      when: false
      register: skipped_loop
    - debug: msg="{{ skipped_loop.results | length }} items skipped"
""")


@pytest.mark.parametrize("use_strategy", [False, True])
def test_lookup_loop_undefined_is_deferred_until_when(tmp_path, use_strategy):
    _, recap = _assert_parity(tmp_path, """
- hosts: localhost
  gather_facts: false
  tasks:
    - debug: msg=unreachable
      delegate_to: localhost
      with_list: "{{ missing_loop }}"
      when: false
      register: skipped_loop
    - assert:
        quiet: true
        that: skipped_loop is skipped
    - debug: msg=unreachable
      with_list: "{{ missing_loop }}"
      ignore_errors: true
    - debug: msg=unreachable
      with_dict: ["ordinary"]
      when: false
      ignore_errors: true
""", use_strategy=use_strategy)
    assert recap == ("3", "0", "0", "0", "1", "0", "2")


def test_delegated_task_ignores_unrelated_undefined_context_values(tmp_path):
    messages, recap = _assert_parity(tmp_path, """
- hosts: localhost
  gather_facts: false
  vars:
    unused: "{{ missing_scalar }}"
    unused_mapping: {nested: "{{ missing_mapping_value }}"}
    unused_list: ["{{ missing_list_value }}"]
    used: fixture
  tasks:
    - command: {argv: [printf, '%s', "{{ used }}"]}
      delegate_to: localhost
      changed_when: false
      register: delegated
    - debug: {msg: "{{ delegated.stdout }}"}
""", use_strategy=True)
    assert messages == ["fixture"]
    assert recap == ("2", "0", "0", "0", "0", "0", "0")


def test_delegated_runtime_template_resolves_only_used_lookup_variables(tmp_path):
    playbook = _write(tmp_path, """
- hosts: localhost
  gather_facts: false
  tasks:
    - copy:
        dest: "{{ playbook_dir }}/runtime.j2"
        content: !unsafe >-
          {{ (vars.copy().settings.rows.copy() | first).copy().used }}|
          {{ (vars.items() | selectattr('0', 'equalto', 'settings') | first)[1].rows.copy().pop(0).setdefault('used') }}|
          {{ settings.rows[0].pop('used') }}|{{ 'untouched' if true else unused }}|
          {{ alias.child | default('fallback') }}|
          {%- set current = hostvars[inventory_hostname] -%}
          {%- set first_key = current.keys() | first -%}
          {{ current.values()[0] == current[first_key] }}|{{ current.items()[0][0] == first_key }}|
          {%- set snapshot = current.copy() -%}
          {{ snapshot.values()[0] == current[first_key] }}|{{ snapshot.items()[0][0] == first_key }}
    - template:
        src: "{{ playbook_dir }}/runtime.j2"
        dest: "{{ playbook_dir }}/output.txt"
      delegate_to: localhost
      vars:
        settings:
          rows:
            - used: >-
                {{ lookup('pipe', 'printf used >> ' ~ ((playbook_dir ~ '/lookups') | quote) ~ '; printf hello') }}/tail
              unused: >-
                {{ lookup('pipe', 'printf sibling >> ' ~ ((playbook_dir ~ '/lookups') | quote)) }}/tail
            - >-
              {{ lookup('pipe', 'printf later >> ' ~ ((playbook_dir ~ '/lookups') | quote)) }}/tail
        unused: >-
          {{ lookup('pipe', 'printf unused >> ' ~ ((playbook_dir ~ '/lookups') | quote)) }}/tail
        alias: "{{ missing }}"
""")
    _, recap = _ansible(playbook, tmp_path, strategy="ansiroll.core.ansiroll")
    assert recap == ("2", "2", "0", "0", "0", "0", "0")
    assert (tmp_path / "output.txt").read_text() == (
        "hello/tail| hello/tail| hello/tail|untouched| fallback|True|True|True|True"
    )
    assert (tmp_path / "lookups").read_text() == "used"


def test_until_and_assert_errors_and_invalid_ignore_errors(tmp_path):
    from ansible.release import __version__
    from packaging.version import Version

    if Version(__version__) < Version("2.19"):
        pytest.skip("checks ansible-core 2.19+ registered error results")
    msgs, recap = _assert_parity(tmp_path, """
- hosts: localhost
  gather_facts: false
  tasks:
    - command: "true"
      register: outcome
      until: outcome.missing.field
      ignore_errors: true
    - debug:
        msg: >-
          {{ outcome.changed }}/{{ outcome.rc is defined }}/{{ outcome.attempts is defined }} /
          {{ outcome.msg }}
    - assert: {that: [missing_assertion]}
      register: assertion_result
      ignore_errors: true
    - debug: msg="{{ assertion_result.msg }}"
    - debug: msg=skipped
      when: false
      ignore_errors: "{{ 'maybe' }}"
    - debug: msg=unreachable
      ignore_errors: "{{ 'maybe' }}"
""")
    modern = Version(__version__) >= Version("2.21")
    until_prefix = "An 'until' expression failed: " if modern else ""
    assert msgs == [
        "False/False/False / Task failed: " + until_prefix
        + "Error while evaluating conditional: object of type 'dict' has no attribute 'missing'",
        "Task failed: Error while evaluating conditional: 'missing_assertion' is undefined",
    ]
    if modern:
        assert recap == ("4", "0", "0", "1", "1", "0", "2")
    else:
        assert recap == ("5", "0", "0", "0", "1", "0", "3")


def test_break_when_error_fails_the_item(tmp_path):
    from ansible.release import __version__
    from packaging.version import Version

    if Version(__version__) < Version("2.21"):
        pytest.skip("checks ansible-core 2.21 loop result semantics")
    path = _write(tmp_path, """
- hosts: localhost
  gather_facts: false
  tasks:
    - debug: msg="{{ item }}"
      loop: [1, 2, 3]
      loop_control: {break_when: [item.missing]}
      register: outcome
      ignore_errors: true
    - debug:
        msg: "{{ outcome.msg }}/{{ outcome.results | length }}/{{ outcome.results[0].failed }}"
""")
    src, _ = compile_playbook(str(path))
    script = tmp_path / "compiled.py"
    script.write_text(src)
    commands = [
        ansible_playbook_command() + ["-i", "localhost,", "-c", "local", str(path)],
        [sys.executable, str(script)],
    ]
    for command in commands:
        proc = subprocess.run(command, cwd=str(tmp_path), env=_env(),
                              capture_output=True, text=True)
        assert proc.returncode == 0, proc.stdout + proc.stderr
        assert re.search(r"^(?:failed|fatal): .*\(item=1\)", proc.stdout, re.M)
        assert _summary(proc.stdout)[0] == ["One or more items failed/1/True"]


def test_template_omit_does_not_replace_existing_destination(tmp_path):
    from ansible.release import __version__
    from packaging.version import Version

    if Version(__version__) < Version("2.19"):
        pytest.skip("checks ansible-core 2.19+ Omit handling")
    out = tmp_path / "existing.txt"
    out.write_text("unchanged")
    _assert_parity(tmp_path, """
- hosts: localhost
  gather_facts: false
  tasks:
    - template: {src: omit.j2, dest: %s}
      ignore_errors: true
""" % json.dumps(str(out)), {"omit.j2": "{{ missing | default(omit) }}\n"})
    assert out.read_text() == "unchanged"


def test_compiled_condition_uses_controller_core_without_target_ansible(tmp_path):
    from ansible.release import __version__
    from packaging.version import Version

    strict = Version(__version__) >= Version("2.19")
    playbook = _write(tmp_path, """
- hosts: localhost
  gather_facts: false
  tasks:
    - debug: msg=unreachable
      when: "'text sentinel'"
      ignore_errors: true
""")
    script = tmp_path / "compiled.py"
    script.write_text(compile_playbook(str(playbook))[0])
    without_ansible = """
import runpy
import sys

class NoAnsible:
    def find_spec(self, fullname, *args):
        if fullname == 'ansible' or fullname.startswith('ansible.'):
            raise ImportError(fullname)

sys.meta_path.insert(0, NoAnsible())
runpy.run_path(sys.argv[1], run_name='__main__')
"""
    proc = subprocess.run(
        [sys.executable, "-c", without_ansible, str(script)],
        cwd=str(tmp_path), env=_env(), capture_output=True, text=True,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert ("Conditionals must have a boolean result." in proc.stdout) == strict
    assert _summary(proc.stdout) == _ansible(playbook, tmp_path)


def test_debug_nested_undefined_survives_generated_result_reporting(tmp_path):
    from ansible.release import __version__
    from packaging.version import Version

    path = _write(tmp_path, """
- hosts: localhost
  gather_facts: false
  vars:
    details: {items: ["{{ missing_first }}", {other: "{{ missing_second }}"}]}
  tasks:
    - block:
        - debug: {msg: "{{ details }}"}
          register: outcome
      rescue:
        - debug: {msg: rescued}
      always:
        - debug: {msg: always}
    - debug: {var: details}
    - debug: {msg: "continued: {{ outcome.failed }}"}
""")
    script = tmp_path / "compiled.py"
    script.write_text(compile_playbook(str(path))[0])
    ansible = ansible_playbook_command() + ["-i", "localhost,", "-c", "local", str(path)]
    modern = Version(__version__) >= Version("2.19")
    runs = [(ansible, _env()), ([sys.executable, str(script)], _env())]
    if modern:
        runs.append((ansible, dict(_env(), ANSIBLE_STRATEGY="ansiroll.core.ansiroll")))
    for command, env in runs:
        proc = subprocess.run(command, cwd=tmp_path, env=env,
                              capture_output=True, text=True, check=True)
        msgs, recap = _summary(proc.stdout)
        assert msgs == ["rescued", "always", "continued: True"]
        assert recap == ("4", "0", "0", "0", "0", "1", "0")
        assert "'missing_first' is undefined" in proc.stdout
        if modern:
            assert "<< error 1 - 'missing_first' is undefined >>" in proc.stdout
            assert "<< error 2 - 'missing_second' is undefined >>" in proc.stdout
        else:
            assert "VARIABLE IS NOT DEFINED!" in proc.stdout

    raw = subprocess.run([sys.executable, str(script)], cwd=tmp_path,
                         env=dict(_env(), ANSIROLL_RAW="1"),
                         capture_output=True, text=True, check=True)
    state = next(line for line in raw.stdout.splitlines()
                 if line.startswith("__ANSIROLL_STATE__ "))
    assert json.loads(state.split(" ", 1)[1])["vars"]["outcome"]["failed"]


def test_group_by_refresh_preserves_trusted_templates(tmp_path):
    msgs, _ = _assert_parity(tmp_path, """
- hosts: localhost
  gather_facts: false
  vars: {label: rendered}
  tasks:
    - group_by: {key: added}
    - debug: {msg: "{{ group_text }} / {{ group_literal }}"}
""", {"group_vars/added.yml": """
group_text: 'value={{ label }}'
group_literal: !unsafe 'value={{ label }}'
"""}, use_strategy=True)
    assert msgs == ["value=rendered / value={{ label }}"]


def test_group_by_refresh_detects_trust_changes_without_text_changes(tmp_path):
    msgs, _ = _assert_parity(tmp_path, """
- hosts: localhost
  gather_facts: false
  vars: {label: rendered}
  tasks:
    - debug: {msg: "{{ direct }} / {{ nested.values_[0] }}"}
    - group_by: {key: added}
    - debug: {msg: "{{ direct }} / {{ nested.values_[0] }}"}
    - group_by: {key: restored}
    - debug: {msg: "{{ direct }} / {{ nested.values_[0] }}"}
""", {
        "group_vars/all.yml": """
direct: !unsafe '{{ label }}'
nested: {values_: ['{{ label }}']}
""",
        "group_vars/added.yml": """
direct: '{{ label }}'
nested: {values_: [!unsafe '{{ label }}']}
""",
        "group_vars/restored.yml": """
direct: !unsafe '{{ label }}'
nested: {values_: ['{{ label }}']}
""",
    }, use_strategy=True)
    assert msgs == ["{{ label }} / rendered", "rendered / {{ label }}", "{{ label }} / rendered"]


def test_omit_ignore_errors_uses_core_keyword_default(tmp_path):
    from ansible.release import __version__
    from packaging.version import Version

    msgs, recap = _assert_parity(tmp_path, """
- hosts: localhost
  gather_facts: false
  tasks:
    - block:
        - fail: {msg: first}
          ignore_errors: "{{ omit }}"
      rescue:
        - debug: {msg: rescued first}
    - block:
        - fail: {msg: second}
          ignore_errors: "{{ omit }}"
        - debug: {msg: after second}
      ignore_errors: true
      rescue:
        - debug: {msg: rescued second}
""")
    if Version(__version__) >= Version("2.14"):
        assert msgs == ["rescued first", "after second"]
        assert recap[-2:] == ("1", "1")
    else:
        assert msgs == ["rescued first", "rescued second"]
        assert recap[-2:] == ("2", "0")


def test_frozen_values_and_extra_vars_preserve_literal_mappings(tmp_path):
    path = _write(tmp_path, """
- hosts: localhost
  gather_facts: false
  vars:
    label: rendered
    fixed:
      __ansiroll_data__: {'{{ label }}': literal}
  tasks:
    - debug:
        msg: "{{ fixed['__ansiroll_data__'].keys() | first }}/{{ ordinary['__ansiroll_data__'] }}"
""")
    src, _ = compile_playbook(
        str(path), freeze_vars=["fixed"],
        extra_vars={"ordinary": {"__ansiroll_data__": "ordinary"}},
    )
    script = tmp_path / "compiled.py"
    script.write_text(src)
    proc = subprocess.run([sys.executable, str(script)], cwd=tmp_path,
                          env=_env(), capture_output=True, text=True, check=True)
    assert _summary(proc.stdout)[0] == ["{{ label }}/ordinary"]


@pytest.mark.parametrize("enabled", [False, True])
def test_broken_conditional_policy_is_baked(tmp_path, enabled):
    from ansible.release import __version__
    from packaging.version import Version

    if Version(__version__) < Version("2.19"):
        pytest.skip("ALLOW_BROKEN_CONDITIONALS was introduced in 2.19")

    path = _write(tmp_path, """
- hosts: localhost
  gather_facts: false
  tasks:
    - debug: {msg: truthy expression}
      when: "'false'"
      ignore_errors: true
    - debug: {msg: literal number}
      when: 1
      ignore_errors: true
    - debug: {msg: whitespace}
      when: '  '
      ignore_errors: true
    - debug: {msg: rendered empty}
      when: "{{ '' }}"
      ignore_errors: true
    - debug: {msg: skipped}
      when: "[]"
      ignore_errors: true
""")
    env = dict(_env(), ANSIBLE_ALLOW_BROKEN_CONDITIONALS=str(enabled))
    expected = subprocess.run(
        ansible_playbook_command() + ["-i", "localhost,", "-c", "local", str(path)],
        cwd=tmp_path, env=env, capture_output=True, text=True, check=True,
    )
    script = tmp_path / "compiled.py"
    subprocess.run(
        ansiroll_compile_command() + [str(path), "-o",
         str(script), "--tree-shake"], cwd=tmp_path, env=env,
        capture_output=True, text=True, check=True,
    )
    env["ANSIBLE_ALLOW_BROKEN_CONDITIONALS"] = str(not enabled)
    compiled = subprocess.run(
        [sys.executable, str(script)], cwd=tmp_path, env=env,
        capture_output=True, text=True, check=True,
    )
    assert _summary(compiled.stdout) == _summary(expected.stdout)
    assert _summary(expected.stdout)[0] == (
        ["truthy expression", "literal number", "whitespace", "rendered empty"]
        if enabled else []
    )


@pytest.mark.parametrize("use_strategy", [False, True])
def test_set_fact_templates_authored_fact_names(tmp_path, use_strategy):
    _, recap = _assert_parity(tmp_path, """
- hosts: localhost
  gather_facts: false
  vars:
    fact_key: greeting
    fact_value: hello
  tasks:
    - set_fact:
        "{{ fact_key }}": "{{ fact_value }}"
      register: result
    - ansible.builtin.set_fact:
        "fruit_{{ idx }}": "{{ item }}"
      loop: [apple, pear]
      loop_control:
        index_var: idx
    - set_fact:
        !unsafe "{{ fact_key }}": goodbye
      ignore_errors: true
    - assert:
        quiet: true
        that:
          - greeting == 'hello'
          - result.ansible_facts.greeting == 'hello'
          - fruit_0 == 'apple'
          - fruit_1 == 'pear'
""", use_strategy=use_strategy)
    assert recap == ("4", "0", "0", "0", "0", "0", "1")


@pytest.mark.parametrize("use_strategy", [False, True])
def test_set_fact_templates_trusted_names_from_args(tmp_path, use_strategy):
    unsafe_task = """
    - set_fact: {}
      args: '{{ unsafe_args }}'
      ignore_errors: true
""" if MODERN_TEMPLATING else ""
    # Legacy loaders can report their YAML string subclass here.
    key_type_check = "          - fact_args.keys() | list | first | type_debug == 'str'\n" if MODERN_TEMPLATING else ""
    _assert_parity(tmp_path, """
- hosts: localhost
  gather_facts: false
  vars:
    fact_name: greeting
    fact_args:
      '{{ fact_name }}': hello
    unsafe_args:
      !unsafe '{{ fact_name }}': overwritten
  tasks:
    - set_fact: {}
      args: '{{ fact_args }}'
""" + unsafe_task + """
    - assert:
        quiet: true
        that:
          - greeting == 'hello'
""" + key_type_check, use_strategy=use_strategy)


@pytest.mark.skipif(not MODERN_TEMPLATING, reason="legacy Core uses a string omit token")
@pytest.mark.parametrize("use_strategy", [False, True])
def test_set_fact_rejects_trusted_name_that_resolves_to_omit(tmp_path, use_strategy):
    messages, _ = _assert_parity(tmp_path, """
- hosts: localhost
  gather_facts: false
  vars:
    fact_args:
      '{{ omit }}': invalid
  tasks:
    - block:
        - set_fact: {}
          args: '{{ fact_args }}'
      rescue:
        - debug: {msg: rejected-omitted-key}
""", use_strategy=use_strategy)
    assert messages == ["rejected-omitted-key"]


@pytest.mark.skipif(not MODERN_TEMPLATING, reason="uses modern mapping key trust")
@pytest.mark.parametrize("use_strategy", [False, True])
@pytest.mark.parametrize("loop_source", ["'{{ entries }}'", "[{'{{ fact_name }}': hello}]"])
def test_set_fact_preserves_trusted_mapping_keys_in_loop_items(tmp_path, use_strategy, loop_source):
    _assert_parity(tmp_path, """
- hosts: localhost
  gather_facts: false
  vars:
    fact_name: greeting
    entries:
      - '{{ fact_name }}': hello
  tasks:
    - set_fact: {}
      args: '{{ item }}'
      loop: LOOP_SOURCE
    - assert:
        quiet: true
        that: greeting == 'hello'
""".replace("LOOP_SOURCE", loop_source), use_strategy=use_strategy)


@pytest.mark.skipif(not MODERN_TEMPLATING, reason="uses modern mapping key trust")
@pytest.mark.parametrize("use_strategy", [False, True])
def test_set_fact_retains_trusted_keys_in_saved_mapping(tmp_path, use_strategy):
    _assert_parity(tmp_path, """
- hosts: localhost
  gather_facts: false
  vars:
    fact_name: greeting
  tasks:
    - set_fact:
        saved:
          '{{ fact_name }}': hello
    - set_fact: {}
      args: '{{ saved }}'
    - assert:
        quiet: true
        that: greeting == 'hello'
""", use_strategy=use_strategy)


@pytest.mark.skipif(not MODERN_TEMPLATING, reason="uses modern args and omit semantics")
@pytest.mark.parametrize("use_strategy", [False, True])
def test_set_fact_finalizes_selected_args_and_omits_nested_values(tmp_path, use_strategy):
    _assert_parity(tmp_path, """
- hosts: localhost
  gather_facts: false
  vars:
    fact_args:
      status: '{{ never_defined }}'
      details:
        kept: ready
        missing: '{{ never_defined | default(omit) }}'
        items: [ready, '{{ never_defined | default(omit) }}']
  tasks:
    - set_fact:
        status: ready
      args: '{{ fact_args }}'
    - set_fact:
        optional: ready
      args: '{{ optional_facts | default(omit) }}'
    - set_fact:
        literal: unset
      vars:
        omit: unset
    - assert:
        quiet: true
        that:
          - status == 'ready'
          - "details == {'kept': 'ready', 'items': ['ready']}"
          - optional == 'ready'
          - literal == 'unset'
""", use_strategy=use_strategy)


@pytest.mark.skipif(MODERN_TEMPLATING, reason="modern Core finalizes omit separately")
@pytest.mark.parametrize("use_strategy", [False, True])
def test_set_fact_uses_legacy_omit_token_with_task_vars(tmp_path, use_strategy):
    _assert_parity(tmp_path, """
- hosts: localhost
  gather_facts: false
  tasks:
    - set_fact:
        literal: unset
        dropped: '{{ missing | default(omit) }}'
      vars:
        omit: unset
    - assert:
        quiet: true
        that:
          - literal == 'unset'
          - dropped is undefined
""", use_strategy=use_strategy)


@pytest.mark.parametrize("use_strategy", [False, True], ids=["standalone", "strategy"])
def test_set_fact_string_filter_on_omit(tmp_path, use_strategy):
    playbook = """
- hosts: localhost
  gather_facts: false
  tasks:
    - set_fact:
        ready: true
        bare: '{{ omit }}'
        converted: '{{ missing | default(omit) | string }}'
    - assert:
        quiet: true
        that:
          - ready
          - bare is undefined
          - EXPECTED_CONVERSION
"""
    expected = "converted == '<<Omit>>'" if MODERN_TEMPLATING else "converted is undefined"
    if MODERN_TEMPLATING:
        playbook += """
    - set_fact:
        marker: "{{ '__omit_place_holder__ansiroll' | string }}"
        label: '<<Omit>>'
        nested: ['{{ omit }}', '{{ omit | ansible.builtin.string }}']
    - assert:
        quiet: true
        that:
          - marker == '__omit_place_holder__ansiroll'
          - label == '<<Omit>>'
          - nested == ['<<Omit>>']
      check_mode: "{{ true if omit | string == '<<Omit>>' else 'invalid' }}"
"""
    _, recap = _assert_parity(tmp_path, playbook.replace("EXPECTED_CONVERSION", expected), use_strategy=use_strategy)
    assert recap[3] == "0"


@pytest.mark.skipif(not MODERN_TEMPLATING, reason="older parsers consume raw_params as an internal argument")
@pytest.mark.parametrize("use_strategy", [False, True])
def test_set_fact_preserves_an_explicit_raw_params_fact(tmp_path, use_strategy):
    _assert_parity(tmp_path, """
- hosts: localhost
  gather_facts: false
  vars:
    payload: {inner: keep}
  tasks:
    - set_fact:
        _raw_params: "{{ payload }}"
      delegate_to: localhost
    - assert:
        quiet: true
        that:
          - _raw_params.inner == 'keep'
          - inner is undefined
""", use_strategy=use_strategy)


@pytest.mark.parametrize("use_strategy", [False, True])
@pytest.mark.parametrize("expanded", [False, True], ids=["direct", "expanded"])
def test_set_fact_distinguishes_null_and_string_keys(tmp_path, use_strategy, expanded):
    assignment = ("set_fact: {}\n          args: '{{ payload }}'" if expanded
                  else "set_fact: {null: invalid}")
    messages, _ = _assert_parity(tmp_path, """
- hosts: localhost
  gather_facts: false
  vars:
    payload: {null: invalid, 'null': also-invalid}
  tasks:
    - block:
        - ASSIGNMENT
      rescue:
        - debug: {msg: rejected-null-key}
    - set_fact: {'null': valid}
    - debug: {msg: "{{ vars['null'] }}"}
""".replace("ASSIGNMENT", assignment), use_strategy=use_strategy)
    assert messages == ["rejected-null-key", "valid"]


@pytest.mark.skipif(not MODERN_TEMPLATING, reason="modern Core sorts keys before dropping omitted values")
@pytest.mark.parametrize("use_strategy", [False, True])
@pytest.mark.parametrize("key", ["null", "42"])
def test_set_fact_rejects_mixed_key_types_before_omit(tmp_path, use_strategy, key):
    messages, _ = _assert_parity(tmp_path, """
- hosts: localhost
  gather_facts: false
  tasks:
    - block:
        - set_fact: {KEY: '{{ omit }}', good: written}
      rescue:
        - debug: {msg: rejected-mixed-keys}
    - assert: {that: good is undefined, quiet: true}
""".replace("KEY", key), use_strategy=use_strategy)
    assert messages == ["rejected-mixed-keys"]


@pytest.mark.parametrize("use_strategy", [False, True])
def test_loop_preserves_distinct_registered_results(tmp_path, use_strategy):
    _, recap = _assert_parity(tmp_path, """
- hosts: localhost
  gather_facts: false
  vars:
    fruit_names: [apple, pear, orange, plum]
  tasks:
    - shell: printf '%s' "{{ item }}"
      loop: "{{ fruit_names }}"
      register: fruit
    - assert:
        quiet: true
        that: item.stdout == fruit_names[idx]
      loop: "{{ fruit.results }}"
      loop_control:
        index_var: idx
""", use_strategy=use_strategy)
    assert recap == ("2", "1", "0", "0", "0", "0", "0")


def test_mapping_keys_stay_literal(tmp_path):
    msgs, _ = _assert_parity(tmp_path, """
- hosts: localhost
  gather_facts: false
  vars: {label: rendered}
  tasks:
    - set_fact:
        mapping:
          '{{ label }}': trusted
          !unsafe '{{ label }}-literal': untrusted
    - debug:
        msg: "{{ mapping.keys() | list | sort | join(',') }}"
""")
    assert msgs == ["{{ label }},{{ label }}-literal"]


def test_play_vars_see_task_vars_include_params_and_loop_bindings(tmp_path):
    msgs, recap = _assert_parity(tmp_path, """
- hosts: localhost
  gather_facts: false
  vars:
    env: prod
    alias: "{{ env }}"
    chained: "{{ alias }}-x"
  tasks:
    - debug: msg="{{ alias }} {{ chained }}"
    - debug: msg="{{ alias }} {{ chained }}"
      vars: {env: task}
    - debug: msg="{{ alias }} {{ chained }}"
      loop: [loop]
      loop_control: {loop_var: env}
    - debug: msg="{{ alias }} {{ chained }}"
      vars: {env: task}
      loop: [a]
      loop_control: {loop_var: env}
    - debug: msg="{{ alias }}"
      vars: {alias: own}
      loop: [b]
      loop_control: {loop_var: env}
    - include_tasks: inc.yml
      vars: {env: param}
    - include_tasks: inc.yml
      loop: [incloop]
      loop_control: {loop_var: env}
    - debug: msg="{{ alias }} {{ chained }}"
""", {"inc.yml": '- debug: msg="{{ alias }} {{ chained }}"\n'})
    assert msgs == ["prod prod-x", "task task-x", "loop loop-x", "a a-x", "own",
                    "param param-x", "incloop incloop-x", "prod prod-x"]


def test_rebound_play_vars_keep_loop_vars_order_explicit_overrides_and_indirect_reads(tmp_path):
    msgs, _recap = _assert_parity(tmp_path, """
- hosts: localhost
  gather_facts: false
  vars:
    full: "{{ env }}-{{ alias }}"
    pkg: "{{ env }}"
    alias: "{{ env }}"
    debug_mode: "{{ env != 'prod' }}"
    cfg: {name: "{{ env }}"}
    indirect: "{{ vars['env'] }}"
    env: prod
  tasks:
    - debug: msg="{{ full }} {{ cfg.name }} {{ indirect }}"
      vars: {env: task}
    - debug: msg="{{ pkg }}"
      vars: {env: task}
      loop: [a, b]
      loop_control: {loop_var: pkg}
    - debug: msg="debug={{ debug_mode }}"
      vars: {env: dev, debug_mode: false}
""")
    assert msgs == ["task-task task task", "a", "b", "debug=False"]


def test_rebound_indirect_and_container_play_vars_follow_chains_declared_before_them(tmp_path):
    msgs, _recap = _assert_parity(tmp_path, """
- hosts: localhost
  gather_facts: false
  vars:
    outer: "{{ lookup('vars', 'via_indirect') }}"
    via_indirect: "{{ indirect }}"
    indirect: "{{ lookup('vars', 'alias') }}"
    cfg: {name: "{{ alias }}"}
    alias: "{{ env }}"
    env: prod
    a: "{{ a_ind }}"
    a_ind: "{{ lookup('vars', 'b') }}"
    b: "{{ b_ind }}"
    b_ind: "{{ lookup('vars', 'env') }}"
  tasks:
    - debug: msg="{{ indirect }} {{ cfg.name }} {{ via_indirect }} {{ outer }} {{ a }}"
      vars: {env: task}
""")
    assert msgs == ["task task task task task"]


def test_task_vars_read_rebound_play_vars(tmp_path):
    msgs, _recap = _assert_parity(tmp_path, """
- hosts: localhost
  gather_facts: false
  vars:
    env: prod
    alias: "{{ env }}"
    full: "{{ alias }}-{{ suffix }}"
  tasks:
    - debug: msg="{{ alias }} {{ label }} {{ full }}"
      vars: {env: task, label: "{{ alias }}", suffix: "{{ label }}"}
""")
    assert msgs == ["task task task-task"]


def test_registered_result_outranks_templated_play_var(tmp_path):
    msgs, _recap = _assert_parity(tmp_path, """
- hosts: localhost
  gather_facts: false
  vars:
    env: prod
    out: "{{ env }}"
  tasks:
    - command: echo hi
      register: out
      changed_when: false
    - debug: msg="{{ out.stdout }}"
    - debug: msg="{{ out.stdout }}"
      vars: {env: task}
- hosts: localhost
  gather_facts: false
  vars:
    out: literal
  tasks:
    - debug: msg="{{ out.stdout }}"
""")
    assert msgs == ["hi", "hi", "hi"]


def test_vars_files_named_from_facts_load_at_runtime(tmp_path):
    msgs, _recap = _assert_parity(tmp_path, """
- hosts: localhost
  vars:
    from_play: play
    os_name: play
  vars_files:
    - "vars/{{ ansible_system | lower }}.yml"
    - ["missing-{{ ansible_system }}.yml", "fallback.yml"]
  tasks:
    - debug: msg="{{ os_name }} {{ derived }} {{ fb }}"
""", {"vars/linux.yml": 'os_name: linux\nderived: "{{ from_play }}-{{ ansible_facts.system }}"\n',
      "vars/darwin.yml": "os_name: darwin\nderived: darwin\n", "fallback.yml": "fb: fallback\n"})
    assert msgs == ["linux play-Linux fallback"]


def test_rebound_play_vars_render_in_order_through_raw_task_vars(tmp_path):
    msgs, _recap = _assert_parity(tmp_path, """
- hosts: localhost
  gather_facts: false
  vars:
    env: prod
    x: "{{ label }}"
    alias: "{{ env }}"
  tasks:
    - debug: msg="{{ x }}"
      vars: {env: task, label: "{{ alias }}"}
""")
    assert msgs == ["task"]


def test_vars_files_names_ignore_set_fact_and_register_from_earlier_plays(tmp_path):
    msgs, _recap = _assert_parity(tmp_path, """
- hosts: localhost
  gather_facts: false
  tasks:
    - set_fact: {tier: sf}
    - command: echo hi
      register: reg
      changed_when: false
- hosts: localhost
  gather_facts: false
  vars_files:
    - "vars/{{ reg.stdout }}.yml"
  tasks:
    - debug: msg="{{ pick | default('none') }}"
- hosts: localhost
  vars:
    tier: pv
  vars_files:
    - "vars/{{ tier }}{{ ansible_system[:0] }}.yml"
  tasks:
    - debug: msg="{{ pick }} {{ tier }}"
""", {"vars/sf.yml": "pick: from_set_fact\n", "vars/pv.yml": "pick: from_play\n", "vars/hi.yml": "pick: from_reg\n"})
    assert msgs == ["none", "from_play sf"]
