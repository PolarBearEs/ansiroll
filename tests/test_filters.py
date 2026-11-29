"""Unit tests for the runtime's vendored Jinja2 filters and tests. No Ansible needed."""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from ansiroll import runtime
from ansiroll.runtime import _Templater, _UnsafeTemplate, _f_to_yaml, _yaml_module, _yaml_plain


@pytest.fixture(scope="module")
def t():
    return _Templater()


def render(t, expr, **ctx):
    return t.render_string(expr, ctx)


# A bare "{{ expr }}" returns the native type (matching Ansible native types).
@pytest.mark.parametrize("expr,ctx,expected", [
    ("{{ 'aGVsbG8=' | b64decode }}", {}, "hello"),
    ("{{ 'hi' | b64encode }}", {}, "aGk="),
    ("{{ d | dict2items | length }}", {"d": {"a": 1, "b": 2}}, 2),
    ("{{ [{'key':'k','value':'v'}] | items2dict }}", {}, {"k": "v"}),
    ("{{ a | combine(b) }}", {"a": {"x": 1}, "b": {"y": 2}}, {"x": 1, "y": 2}),
    ("{{ 'a.b.c' | regex_replace('[.]', '_') }}", {}, "a_b_c"),
    ("{{ 'foobar' | regex_search('o+') }}", {}, "oo"),
    ("{{ (1 > 0) | ternary('yes', 'no') }}", {}, "yes"),
    ("{{ [1,2,2,3] | unique | join(',') }}", {}, "1,2,3"),
    ("{{ [[1,2],[3]] | flatten | join(',') }}", {}, "1,2,3"),
    ("{{ '/etc/foo.conf' | basename }}", {}, "foo.conf"),
    ("{{ '/etc/foo.conf' | dirname }}", {}, "/etc"),
    ("{{ 'one  two three' | split }}", {}, ["one", "two", "three"]),
    ("{{ 'one:two:three' | split(':', 1) }}", {}, ["one", "two:three"]),
    ("{{ {'a':1} | type_debug }}", {}, "dict"),
])
def test_filters(t, expr, ctx, expected):
    assert render(t, expr, **ctx) == expected


def test_b64_roundtrip(t):
    enc = render(t, "{{ s | b64encode }}", s="hello world")
    assert render(t, "{{ s | b64decode }}", s=enc) == "hello world"


def test_yaml_filters_parse_and_emit_real_yaml(t):
    assert _yaml_module().__version__ == "5.3.1"
    assert _yaml_module().__with_libyaml__ is False
    parsed = render(
        t,
        "{{ value | from_yaml }}",
        value="enabled: true\nitems:\n  - one\n  - two\nempty: null\n",
    )
    assert parsed == {"enabled": True, "items": ["one", "two"], "empty": None}

    emitted = render(t, "{{ value | to_yaml }}", value={"items": ["one", "two"]})
    assert "items:" in emitted
    assert "- one" in emitted
    assert render(t, "{{ value | from_yaml }}", value=emitted) == {
        "items": ["one", "two"]
    }

    nice = render(t, "{{ value | to_nice_yaml(indent=4) }}", value={
        "nested": {"enabled": True}
    })
    assert "nested:" in nice and "    enabled: true" in nice


def test_from_yaml_uses_the_safe_loader(t, tmp_path):
    marker = tmp_path / "unsafe-yaml-ran"
    expression = "{{ value | from_yaml }}"
    value = "!!python/object/apply:os.mkdir ['%s']" % marker

    result = render(t, expression, value=value)

    import jinja2
    assert isinstance(result, jinja2.Undefined)
    assert not marker.exists()


def test_to_uuid_stable(t):
    a = render(t, "{{ 'x' | to_uuid }}")
    b = render(t, "{{ 'x' | to_uuid }}")
    assert a == b and len(a) == 36


def test_to_datetime_returns_native_values(t):
    assert t.evaluate("'2024-02-29 01:02:03' | to_datetime", {}) == datetime(2024, 2, 29, 1, 2, 3)
    assert t.evaluate(
        "'29/02/2024 01:02:03.456 +0200' | ansible.builtin.to_datetime(format='%d/%m/%Y %H:%M:%S.%f %z')",
        {},
    ) == datetime(2024, 2, 29, 1, 2, 3, 456000, timezone(timedelta(hours=2)))


@pytest.mark.parametrize("offset,hours", [("+02:00", 2), ("Z", 0)])
def test_to_datetime_parses_iso_offsets(t, offset, hours):
    result = t.evaluate("stamp | to_datetime('%Y-%m-%dT%H:%M:%S%z')", {
        "stamp": "2024-02-29T01:02:03" + offset,
    })
    assert result.utcoffset() == timedelta(hours=hours)


@pytest.mark.parametrize("offset,compact", [("+02:00", "+0200"), ("+02:00:00", "+0200"), ("Z", "+0000")])
def test_to_datetime_retries_compact_offsets_on_legacy_python(monkeypatch, offset, compact):
    def compact_strptime(value, pattern):
        if not value.endswith(" " + compact):
            raise ValueError("legacy parser requires a compact numeric offset")
        return datetime.strptime(value, pattern)

    monkeypatch.setattr(runtime, "sys", SimpleNamespace(version_info=(3, 5)))
    monkeypatch.setattr(runtime, "_dt", SimpleNamespace(datetime=SimpleNamespace(strptime=compact_strptime)))
    pattern = "%z %Y-%m-%dT%H:%M:%S"
    assert runtime._f_to_datetime(offset + " 2024-02-29T01:02:03", pattern) == datetime.strptime(
        compact + " 2024-02-29T01:02:03", pattern,
    )


def test_to_datetime_does_not_rewrite_offset_shaped_literals(monkeypatch):
    monkeypatch.setattr(runtime, "sys", SimpleNamespace(version_info=(3, 5)))
    with pytest.raises(ValueError, match="does not match format"):
        runtime._f_to_datetime("2024-02-29 +02:00 +0900", "%Y-%m-%d +0200 %z")


def test_to_datetime_legacy_offset_requires_uppercase_z_at_directive(monkeypatch):
    monkeypatch.setattr(runtime, "sys", SimpleNamespace(version_info=(3, 5)))
    with pytest.raises(ValueError, match="does not match format"):
        runtime._f_to_datetime("TZ=z", "TZ=%z")


def test_to_datetime_legacy_offset_leaves_trailing_format_fields(monkeypatch):
    def compact_strptime(value, pattern):
        if not value.endswith(" +0200"):
            raise ValueError("legacy parser requires a compact numeric offset")
        return datetime.strptime(value, pattern)

    monkeypatch.setattr(runtime, "sys", SimpleNamespace(version_info=(3, 5)))
    monkeypatch.setattr(runtime, "_dt", SimpleNamespace(datetime=SimpleNamespace(strptime=compact_strptime)))
    result = runtime._f_to_datetime("+02:00:00", "%z:%S")
    assert result.utcoffset() == timedelta(hours=2)
    assert result.second == 0


@pytest.mark.parametrize("offset", ["+02:30:45.123", "-00:00:00.2", "-023045.12"])
def test_to_datetime_legacy_subminute_offsets_fail_explicitly(monkeypatch, offset):
    monkeypatch.setattr(runtime, "sys", SimpleNamespace(version_info=(3, 5)))
    stamp = "2024-02-29 " + offset
    pattern = "%Y-%m-%d %z"
    with pytest.raises(ValueError, match="cannot represent a UTC offset with seconds or fractions"):
        runtime._f_to_datetime(stamp, pattern)


def test_to_datetime_legacy_offset_rejects_inconsistent_colons(monkeypatch):
    monkeypatch.setattr(runtime, "sys", SimpleNamespace(version_info=(3, 5)))
    with pytest.raises(ValueError, match="does not match format"):
        runtime._f_to_datetime("+02:00000", "%z%f")


def test_to_datetime_uses_controller_timezone_names(monkeypatch):
    monkeypatch.setattr(runtime, "_INJECTED_TIMEZONE_NAMES", ("UTC", "GMT", "EST", "EDT"), raising=False)
    stamp = "2024-02-29 12:00:00 EST"
    pattern = "%Y-%m-%d %H:%M:%S %Z"
    assert runtime._f_to_datetime(stamp, pattern) == datetime(2024, 2, 29, 12)
    value = runtime._f_to_datetime(stamp + " -0500", pattern + " %z")
    assert value.tzname() == "EST"
    assert value.utcoffset() == timedelta(hours=-5)
    with pytest.raises(ValueError, match="does not match format"):
        runtime._f_to_datetime("2024-02-29 12:00:00 PST", pattern)


@pytest.mark.parametrize("expr,ctx,expected", [
    ("{{ '10' is version('9', '>=') }}", {}, True),
    ("{{ '8' is version('10', '>=') }}", {}, False),
    ("{{ '10' is version('10', '==') }}", {}, True),
    ("{{ 'buster' is match('bus') }}", {}, True),
    ("{{ 'buster' is search('ste') }}", {}, True),
    ("{{ r is changed }}", {"r": {"changed": True}}, True),
    ("{{ r is succeeded }}", {"r": {"failed": False}}, True),
    ("{{ r is successful }}", {"r": {"failed": True}}, False),
    ("{{ r is failed }}", {"r": {"failed": True}}, True),
    ("{{ r is skipped }}", {"r": {"skipped": True}}, True),
])
def test_tests(t, expr, ctx, expected):
    assert render(t, expr, **ctx) == expected


def test_native_object_returned(t):
    # A bare expression should return the native object, not a string.
    out = t.render_string("{{ items }}", {"items": [1, 2, 3]})
    assert out == [1, 2, 3]


def test_when_evaluation(t):
    assert t.evaluate("x == 1 and y > 2", {"x": 1, "y": 3}) is True
    assert t.evaluate("x == 2", {"x": 1}) is False


def test_recursive_templating(t):
    # A var whose value is itself a template must resolve fully (like Ansible).
    ctx = {"full": "{{ d }}/{{ f }}", "d": "/opt/x", "f": "c.yml"}
    assert t.render_string("run {{ full }}", ctx) == "run /opt/x/c.yml"
    assert t.render_string("{{ full }}", ctx) == "/opt/x/c.yml"


def test_recursion_does_not_loop_forever(t):
    # A self-referential template terminates as a captured recursion error
    # (raises where used), like Ansible's "Recursive loop detected".
    import jinja2
    ctx = {"a": "{{ a }}"}
    out = t.render_string("{{ a }}", ctx)
    assert isinstance(out, jinja2.Undefined)
    assert "Recursive loop detected" in getattr(out, "_undefined_hint", "")


@pytest.mark.parametrize(
    "expression, expected",
    [
        ("{{ '' | missing_filter }}", "No filter named 'missing_filter'"),
        ("{{ '' is missing_test }}", "No test named 'missing_test'"),
        (
            "{{ [{}] | selectattr('failed', 'asdf ', true) }}",
            "No test named 'asdf '",
        ),
    ],
)
def test_missing_jinja_plugin_errors_match_ansible(t, expression, expected):
    import jinja2

    out = t.render_string(expression, {})

    assert isinstance(out, jinja2.Undefined)
    assert expected in getattr(out, "_undefined_hint", "")


def test_configured_role_datetime_filter_is_not_reloaded_on_activation(monkeypatch):
    from ansiroll.runtime import Runtime

    monkeypatch.setattr("ansiroll.runtime._ANSIROLL_CORE_VERSION", "2.21.1")
    runtime = Runtime({}, "", {})
    loaded = []

    def load(plugin, method):
        loaded.append(plugin["name"])
        return {"to_datetime": lambda value: "fixture"}

    monkeypatch.setattr(runtime.templater, "_load_jinja_plugin", load)
    runtime.templater.register_plugins([{
        "name": "fixture", "kind": "filter", "legacy_datetime_only": True,
        "legacy_datetime_configured": True, "legacy_datetime_role_dir": "fixture-role",
    }])
    source = "{{ 'example' | ansible.legacy.to_datetime }}"
    assert runtime.template(source, runtime.ctx()) == "fixture"
    runtime.templater.activate_datetime_roles(("fixture-role",))
    assert runtime.template(source, runtime.ctx()) == "fixture"
    assert loaded == ["fixture"]


@pytest.mark.parametrize("core_version", ["2.14", "2.18", "2.19", "2.21"])
def test_legacy_to_datetime_inspects_local_markers_on_modern_core(monkeypatch, core_version):
    from ansiroll import runtime

    monkeypatch.setattr(runtime, "_ANSIROLL_CORE_VERSION", core_version)
    templater = _Templater()
    templater.register_plugins([{"kind": "filter", "name": "date_filters", "source": """
class DateFilter:
    @property
    def accept_args_markers(self):
        raise ValueError("fixture plugin load failure")

    def __call__(self, value):
        return "local date"

class FilterModule:
    def filters(self):
        return {"to_datetime": DateFilter()}
"""}, {"kind": "filter", "name": "later_dates", "source": """
class FilterModule:
    def filters(self):
        return {"to_datetime": lambda value: "later local date"}
"""}])

    ctx = {"stamp": "2024-2-9 1:2:3"}
    out = templater.render_string("{{ stamp | ansible.legacy.to_datetime }}", ctx)
    if core_version in ("2.14", "2.18"):
        assert out == "local date"
    else:
        assert "filter plugin 'ansible.legacy.to_datetime' failed to load: fixture plugin load failure" in out._undefined_hint
    assert templater.render_string("{{ stamp | ansible.builtin.to_datetime | string }}", ctx) == "2024-02-09 01:02:03"


@pytest.mark.parametrize("accept_markers", [False, True])
@pytest.mark.parametrize(("argument", "mode"), [
    ("{'stamp': missing_date}", "dict"),
    ("{'nested': [missing_date]}", "nested"),
    ("(missing_date,)", "tuple"),
    ("[missing_date]", "iterate"),
    ("[missing_date]", "sort"),
    ("dates", "sort"),
    ("['present', missing_date]", "remove"),
    ("dates", "remove"),
    ("['present', missing_date]", "contains"),
    ("dates", "contains"),
    ("[missing_date]", "add"),
    ("dates", "add"),
    ("[missing_date]", "radd"),
    ("dates", "radd"),
    ("[missing_date]", "read_add"),
    ("dates", "read_add"),
    ("['present', missing_date]", "repeat"),
    ("dates", "repeat"),
    ("['present', missing_date]", "read_repeat"),
    ("dates", "read_repeat"),
    ("[missing_date]", "mixed_add"),
    ("{'stamp': missing_date}", "ignore"),
])
def test_legacy_datetime_filter_observes_inline_container_members(monkeypatch, accept_markers, argument, mode):
    monkeypatch.setattr(runtime, "_ANSIROLL_CORE_VERSION", "2.21")
    templater = runtime.Runtime({}, "", {}).templater
    templater.register_plugins([{"kind": "filter", "name": "local_dates", "source": """
def read_date(value, mode, alternate):
    if mode == "dict":
        value.get("stamp")
    elif mode == "nested":
        value["nested"][0]
    elif mode == "tuple":
        value[0]
    elif mode == "iterate":
        return map(lambda member: "fixture", value)
    elif mode == "sort":
        value.sort(key=lambda member: 0)
    elif mode == "remove":
        value.remove("present")
    elif mode == "contains":
        "present" in value
    elif mode == "add":
        value + ["other"]
    elif mode == "radd":
        ["other"] + value
    elif mode == "read_add":
        (value + ["other"])[-2]
    elif mode == "repeat":
        2 * value
        value * 2
    elif mode == "read_repeat":
        (value * 2)[-1]
    elif mode == "mixed_add":
        value + alternate
        alternate + value
    return "kept"

read_date.accept_lazy_markers = %r

class FilterModule:
    def filters(self):
        return {"to_datetime": read_date}
""" % accept_markers}])
    source = "{{ %s | ansible.legacy.to_datetime(%r, dates) | default('missing') }}" % (argument, mode)
    context = {"dates": ["present", "{{ missing_date }}"]}
    if mode in ("ignore", "add", "radd", "repeat", "mixed_add") or accept_markers:
        assert templater.render_string(source, context) == (["fixture"] if mode == "iterate" else "kept")
    else:
        assert templater.render_string(source, context) == "missing"


def test_legacy_datetime_filter_cache_is_limited_to_condition(monkeypatch):
    monkeypatch.setattr(runtime, "_ANSIROLL_CORE_VERSION", "2.21")
    templater = runtime.Runtime({}, "", {}).templater
    templater.register_plugins([{"kind": "filter", "name": "fixture_dates", "source": """
class FilterModule:
    def filters(self):
        return {"to_datetime": lambda values: values.count("present")}
"""}])
    for _ in range(3):
        assert templater.evaluate("dates | ansible.legacy.to_datetime == 0", {"dates": ["present"]})
        assert templater._datetime_filter_lists is None


def test_legacy_datetime_filter_reuses_jinja_list_observations(monkeypatch):
    monkeypatch.setattr(runtime, "_ANSIROLL_CORE_VERSION", "2.21")
    templater = runtime.Runtime({}, "", {}).templater
    templater.register_plugins([{"kind": "filter", "name": "fixture_dates", "source": """
class FilterModule:
    def filters(self):
        return {"to_datetime": lambda values: "%d:%s" % (values.count("present"), values[0])}
"""}])
    calls = []

    def observed():
        calls.append(None)
        return "present"

    templater.env.globals["observed"] = observed
    result = templater.render_string(
        "{% set first = dates[0] %}{{ dates | ansible.legacy.to_datetime }}:{{ dates[0] }}",
        {"dates": ["{{ observed() }}", "{{ undefined }}"]},
    )
    assert result == "1:present:present"
    assert len(calls) == 1


def test_bundled_datetime_modules_follow_templater_lifetime(monkeypatch):
    import gc
    import sys

    monkeypatch.setattr(runtime, "_ANSIROLL_CORE_VERSION", "2.21")
    plugin = {
        "kind": "filter", "name": "lifecycle_fixture", "legacy_datetime_only": True,
        "source": """
class FilterModule:
    def filters(self):
        return {"to_datetime": lambda value: __name__}
""",
    }
    templaters = [_Templater() for _ in range(3)]
    for templater in templaters:
        templater.register_plugins([plugin])
    del templater
    names = [templater.render_string("{{ 'fixture' | ansible.legacy.to_datetime }}", {})
             for templater in templaters]
    assert len(set(names)) == len(names)
    assert all(name in sys.modules for name in names)
    templaters.clear()
    gc.collect()
    assert all(name not in sys.modules for name in names)


@pytest.mark.parametrize("entry_point", ["standalone", "agent", "startup-error"])
def test_runtime_unregisters_jinja_plugins_that_keep_the_environment(monkeypatch, entry_point):
    import sys

    monkeypatch.setattr(runtime, "_ANSIROLL_CORE_VERSION", "2.21")
    plugin = {
        "kind": "filter", "name": "lifecycle_fixture", "legacy_datetime_only": True,
        "source": """
from jinja2 import pass_environment

environment = None

@pass_environment
def to_datetime(env, value):
    global environment
    environment = env
    return __name__

class FilterModule:
    def filters(self):
        return {"to_datetime": to_datetime}
""",
    }
    plays = [{"jinja_plugins": [plugin]}]
    names = []

    def observe(templater):
        name = templater.render_string("{{ 'fixture' | ansible.legacy.to_datetime }}", {})
        assert sys.modules[name].environment._ansiroll_templater is templater
        names.append(name)

    def run_nodes(rt, *args, **kwargs):
        if not names:
            observe(rt.templater)

    monkeypatch.setattr(runtime.Runtime, "run_nodes", run_nodes)
    if entry_point == "standalone":
        assert runtime.main(plays, {}, "", pretty=True) == 0
    elif entry_point == "startup-error":
        def fail_alias(templater, *args):
            observe(templater)
            raise RuntimeError("fixture inventory alias failure")

        monkeypatch.setattr(runtime, "_standalone_inventory_alias", fail_alias)
        with pytest.raises(RuntimeError, match="fixture inventory alias failure"):
            runtime.main(plays, {}, "", host_vars={"inventory_hostname": "{{ fixture }}"},
                         launcher_host="localhost", pretty=True)
    else:
        for name, value in {"PLAYS": plays, "MODULES": {}, "ANSIBALLZ_CODE": ""}.items():
            monkeypatch.setattr(runtime, name, value, raising=False)
        monkeypatch.setattr(runtime.os, "dup", lambda fd: 99)
        monkeypatch.setattr(runtime.os, "dup2", lambda source, dest: None)
        monkeypatch.setattr(runtime, "_chan_send", lambda fd, frame: None)
        monkeypatch.setattr(sys, "stdout", sys.stdout)
        monkeypatch.delenv("ANSIROLL_ACCELERATED_MODULES", raising=False)
        monkeypatch.delenv("ANSIROLL_FAST_FACTS", raising=False)
        runtime.agent_main()

    assert len(names) == 1
    try:
        assert names[0] not in sys.modules
    finally:
        sys.modules.pop(names[0], None)


@pytest.mark.parametrize("method", ["extend", "__iadd__", "__imul__"])
@pytest.mark.parametrize("location", ["template", "filter"])
@pytest.mark.parametrize("observed_before", [False, True])
def test_datetime_filter_list_keeps_duplicated_slots_independent(monkeypatch, method, location, observed_before):
    monkeypatch.setattr(runtime, "_ANSIROLL_CORE_VERSION", "2.21")
    rt = runtime.Runtime({}, "", {})
    rt.templater._datetime_filter_lists = {}
    source = runtime._LazyTplList(["present", "{{ undefined }}"], rt, {})
    dates = source if location == "template" else source._datetime_view()
    if observed_before:
        assert dates[0] == "present"
    original_iter = runtime._LazyTplList.__iter__

    def bounded_iter(value):
        assert value is not dates, "self-extension iterated over the list being extended"
        return original_iter(value)

    monkeypatch.setattr(runtime._LazyTplList, "__iter__", bounded_iter)
    result = getattr(dates, method)(2 if method == "__imul__" else dates)
    assert result is (None if method == "extend" else dates)
    assert len(dates) == 4
    if location == "template":
        assert list.copy(dates) == ["present", "{{ undefined }}"] * 2
        view = dates._datetime_view()
    else:
        view = dates
    assert dates[0] == "present"
    assert view.count("present") == (2 if observed_before else 1)
    assert dates[2] == "present"
    assert view.count("present") == 2


@pytest.mark.parametrize("core_version", ["2.14", "2.18", "2.19", "2.21"])
@pytest.mark.parametrize(("result", "expected"), [
    ("iter([1, 2])", [1, 2]),
    ("range(1, 3)", [1, 2]),
    ("{'day': 1}.keys()", ["day"]),
    ("{'day': 1}.values()", [1]),
    ("{'day': 1}.items()", [("day", 1)]),
])
def test_legacy_datetime_filter_materializes_results(monkeypatch, core_version, result, expected):
    monkeypatch.setattr(runtime, "_ANSIROLL_CORE_VERSION", core_version)
    templater = _Templater()
    templater.register_plugins([{"kind": "filter", "name": "local_dates", "source": """
class FilterModule:
    def filters(self):
        return {"to_datetime": lambda _: %s}
""" % result}])
    assert templater.render_string("{{ 0 | ansible.legacy.to_datetime }}", {}) == expected
    assert templater.render_string("{{ 0 | ansible.legacy.to_datetime | length }}", {}) == len(expected)


def test_lookup_templates_nested_constant_terms(t):
    assert render(t, "{{ lookup('list', ['{{ 1 }}']) }}") == [1]
    assert render(t, "{{ lookup('dict', {'key': '{{ 1 }}'}) }}") == {
        "key": "key", "value": 1,
    }


def test_lookup_templates_embedded_command(t):
    assert render(t, "{{ lookup('pipe', 'printf \\\"{{ value }}\\\"') }}",
                  value="hello") == "hello"


def test_embedded_template_constants_are_not_rendered_outside_lookups(t):
    assert render(t, 'echo {{ "{{ 1 }}" }}') == "echo {{ 1 }}"
    assert render(t, "{% set a = '{{ 1 }}' %}{{ a }}") == "{{ 1 }}"


def test_embedded_template_constant_is_not_rendered_again(monkeypatch):
    templater = _Templater()
    source = '{{ prefix }} {{ "{{ service }}" }}'
    parse = templater.env.parse
    calls = []

    def counted_parse(value, *args, **kwargs):
        calls.append(value)
        return parse(value, *args, **kwargs)

    monkeypatch.setattr(templater.env, "parse", counted_parse)
    ctx = {"prefix": "one", "service": "running"}
    assert templater.render_string(source, ctx) == "one {{ service }}"
    ctx["prefix"] = "two"
    assert templater.render_string(source, ctx) == "two {{ service }}"
    # Rendered output is never templated again, so no AST scan is needed.
    assert calls == []


def test_normal_render_skips_embedded_constant_ast_scan(monkeypatch):
    templater = _Templater()
    monkeypatch.setattr(
        templater.env, "parse",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("unexpected AST scan")),
    )
    assert templater.render_string("service={{ service }}", {
        "service": "running",
    }) == "service=running"


def test_to_json_captures_undecryptable_vault(t):
    import jinja2
    out = render(t, "{{ value | to_json }}", value={
        "nested": {"__ansiroll_vault__": "$ANSIBLE_VAULT;1.1;AES256\n00"},
    })
    assert isinstance(out, jinja2.Undefined)
    assert "undecryptable variable" in getattr(out, "_undefined_hint", "")


def test_unsafe_filter_result_is_not_templated_again(t):
    assert render(t, "{{ value }}", value=_UnsafeTemplate("{{ 1 }}")) == "{{ 1 }}"


def test_to_yaml_keeps_tuple_keys_hashable():
    assert _f_to_yaml({("a", "b"): 1}) == "? - a\n  - b\n: 1\n"


def test_to_yaml_preserves_shared_and_recursive_containers():
    x = ["leaf"]
    for _ in range(30):
        x = [x, x]
    assert len(_f_to_yaml(x)) < 10000

    loop = []
    loop.append(loop)
    assert _f_to_yaml(loop) == "&id001\n- *id001\n"


def test_to_yaml_detects_recursion_through_lazy_containers():
    from ansiroll.runtime import _LazyTplList

    loop = []
    loop.append(loop)
    assert _f_to_yaml(_LazyTplList(loop, None, {})) == "&id001\n- *id001\n"


class _StubRuntime(object):
    def __init__(self, vars=None):
        self.vars = vars or {}

    def template(self, value, ctx):
        return _Templater().render_string(value, ctx)

    def _pin_magic_vars(self, ctx):
        pass


def test_to_yaml_renders_aliased_lazy_list_per_context():
    from ansiroll.runtime import _LazyTplList

    rt = _StubRuntime()
    shared = ["{{ name }}"]
    value = [_LazyTplList(shared, rt, {"name": "play"}),
             _LazyTplList(shared, rt, {"name": "task"})]
    assert _f_to_yaml(value) == "- - play\n- - task\n"


def test_to_yaml_detects_recursion_through_dynamic_lazy_containers():
    from ansiroll.runtime import _LazyTplList

    loop = []
    loop.append(loop)
    view = _LazyTplList(loop, _StubRuntime({"x": 1}), {}, dynamic=True)
    assert _f_to_yaml(view) == "&id001\n- *id001\n"


def test_yaml_plain_preserves_cycles_through_tuples():
    items = []
    value = (items,)
    items.append(value)

    plain = _yaml_plain(value)

    assert plain[0][0] is plain
    assert _f_to_yaml(value) == "&id001\n- - *id001\n"
