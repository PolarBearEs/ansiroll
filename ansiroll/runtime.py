#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Ansiroll runtime.

This module is inlined verbatim into every compiled playbook file. It is a tiny,
self-contained Ansible-task interpreter: it templates args/conditions, evaluates
``when``, expands ``loop``, runs embedded AnsiballZ modules as subprocesses, tracks
``register``/facts, runs handlers, and emits one framed JSON result per task on
stdout so a controller (or a human) can reconstruct normal ok/changed/failed
reporting.

Generated agents bundle Jinja2 and MarkupSafe, so target hosts need only the
Python standard library. Importing this module directly uses the controller's
installed Jinja2.
"""

import ast
import datetime as _dt
import base64
from decimal import Decimal
import json
import operator
import os
import struct
import selectors
import subprocess
import sys
import time
import hashlib
import re
import shlex
from collections import ChainMap
from collections.abc import Generator, ItemsView, KeysView, MutableMapping, MutableSequence, ValuesView
from contextlib import contextmanager
from functools import partial, wraps
from itertools import groupby
from numbers import Number

RESULT_MARKER = "__ANSIROLL_RESULT__"
STATE_MARKER = "__ANSIROLL_STATE__"
STATS_MARKER = "__ANSIROLL_STATS__"


# ansible-core version of the controller that compiled this artifact. The
# compiler bakes it into the generated source; target hosts usually have no
# Ansible, and any Ansible they do have is irrelevant to the compiled semantics.
_ANSIROLL_CORE_VERSION = None
_ANSIROLL_INVENTORY_ADDRESS_PATTERNS = ()
_GATHER_STRING_METHODS = {"split", "rsplit", "strip", "lstrip", "rstrip"}


def _core_at_least(major, minor, patch=0):
    """Feature gate on the compiling controller's ansible-core version."""
    version = _ANSIROLL_CORE_VERSION
    if not version:
        # Imported directly on the controller (not compiled): use its Ansible.
        try:
            from ansible.release import __version__ as version
        except Exception:
            return False
    match = re.match(r"^(\d+)\.(\d+)(?:\.(\d+))?", str(version))
    return bool(match) and tuple(int(part or 0) for part in match.groups()) >= (major, minor, patch)


def _legacy_templating():
    return _core_at_least(2, 10) and not _core_at_least(2, 19)


def _legacy_non_native(ctx):
    config = ctx.get("__ansiroll_controller_config") or {}
    return config.get("DEFAULT_JINJA2_NATIVE") is False and _legacy_templating()


def _bare_null_variable(source, ctx):
    # Legacy Templar's anchored match also accepts a single final LF.
    bare = re.match(r"^\{\{\s*(\w+)\s*\}\}$", source) if isinstance(source, str) else None
    return bare is not None and bare.group(1) in ctx and ctx[bare.group(1)] is None


_DEFER_LOOKUP_NAMES = "__ansiroll_defer_lookup_names"
_TEMPLATE_FILE_TEXT = "__ansiroll_template_file_text"
_CHECK_MODE_TEMPLATE = "__ansiroll_check_mode_template"
_LEGACY_NATIVE_KEYWORD = object()
_LOOP_CONTROL_TEMPLATE = "__ansiroll_loop_control_template"
_INCLUDE_APPLY_FLAGS = "__ansiroll_apply_flags"
_LEGACY_SETUP_TEMPLATE = "__ansiroll_legacy_setup_template"


class _OmittedApplyBecome:
    """Keep the inherited default while deferring inventory lookup to the task."""

    def __init__(self, fallback, parent=None):
        self.fallback = fallback
        self.parent = parent


def _rendered_number(value, source, ctx):
    if isinstance(value, Number) and not isinstance(value, bool) and _legacy_non_native(ctx):
        # A bare name preserves the type only when its original value is numeric.
        bare = re.match(r"^\{\{\s*(\w+)\s*\}\}$", source)
        if bare is None or not isinstance(dict.get(ctx, bare.group(1)), Number):
            return str(value)
    return value


def _legacy_setup_literal_input(source, ctx):
    bare = re.match(r"^\{\{\s*(\w+)\s*\}\}$", source)
    return dict.get(ctx, bare.group(1), _MISSING_VARS_FILE_INPUT) if bare else _MISSING_VARS_FILE_INPUT


def _legacy_setup_null_value(source, ctx):
    if _legacy_setup_literal_input(source, ctx) is None:
        return (ctx.get("__ansiroll_controller_config") or {}).get("DEFAULT_NULL_REPRESENTATION")
    # The expression contributes no text, but Jinja still emits its surrounding data.
    env = jinja2.Environment(keep_trailing_newline=True)
    text = "".join(value for _, kind, value in env.lex(source) if kind == "data")
    trailing = len(source) - len(source.rstrip("\n"))
    rendered_trailing = len(text) - len(text.rstrip("\n"))
    return text + "\n" * (trailing - rendered_trailing)


_VARS_SNAPSHOT_EXCLUDED = frozenset({
    "vars", "__ansiroll_controller_config", "__ansiroll_controller_env",
    "__ansiroll_search_dirs", "__ansiroll_lazy_selector_members", "__ansiroll_vars_file_selector",
    "__ansiroll_setup_controller_lookups",
    _DEFER_LOOKUP_NAMES, _TEMPLATE_FILE_TEXT, _INCLUDE_APPLY_FLAGS, _CHECK_MODE_TEMPLATE,
    _LEGACY_SETUP_TEMPLATE, _LOOP_CONTROL_TEMPLATE,
})


def _vars_snapshot(ctx):
    # Ansible exposes a shallow copy of the task context under the magic
    # variable. From 2.20 onward it also exposes one nested copy under 'vars'.
    snapshot = {key: value for key, value in ctx.items() if key not in _VARS_SNAPSHOT_EXCLUDED}
    if _core_at_least(2, 20):
        snapshot["vars"] = dict(snapshot)
    return snapshot


# Persistent worker: one long-lived process per privilege level. It keeps each
# module's decoded zip in RAM (decode-once) and forks a child per task -- the fork
# inherits the already-decoded zips and compiled module_utils copy-on-write, so the
# per-task cost is just running the module body. Isolation (modules call sys.exit /
# mutate globals) comes from the fork. Protocol: length-prefixed JSON frames on
# stdin (requests) and stdout (responses); module stdout/stderr are captured per
# task via pipes so they never corrupt the response channel.
_WORKER_CODE = None
# __ANSIROLL_WORKER_CODE__


def _worker_source():
    global _WORKER_CODE
    if _WORKER_CODE is None:
        with open(os.path.join(os.path.dirname(__file__), "worker.py"), "r") as worker_file:
            _WORKER_CODE = worker_file.read()
    return _WORKER_CODE

class _WorkerStderr:
    """Drain diagnostics alongside request writes and response reads."""

    def __init__(self, proc):
        self.stream = proc.stderr
        self.tail = b""
        os.set_blocking(proc.stdin.fileno(), False)
        os.set_blocking(self.stream.fileno(), False)
        self.selector = selectors.DefaultSelector()
        self.selector.register(self.stream, selectors.EVENT_READ)

    def _drain(self):
        try:
            data = os.read(self.stream.fileno(), 65536)
        except BlockingIOError:
            return
        if data:
            self.tail = (self.tail + data)[-65536:]
        elif self.selector.get_map().get(self.stream.fileno()) is not None:
            self.selector.unregister(self.stream)

    def wait(self, stream, event):
        self.selector.register(stream, event)
        try:
            while True:
                ready = False
                for key, _ in self.selector.select():
                    if key.fileobj is self.stream:
                        self._drain()
                    else:
                        ready = True
                if ready:
                    return
        finally:
            self.selector.unregister(stream)

    def read(self):
        self._drain()
        return self.tail.decode("utf-8", "surrogateescape").strip()

    def close(self):
        self.selector.close()
        self.stream.close()


# __ANSIROLL_JINJA_BUNDLE__
import jinja2  # type: ignore
from jinja2.nativetypes import NativeCodeGenerator


# Sentinel for the `omit` magic variable; args/env entries equal to it are
# dropped before the module runs (mirrors Ansible's omit placeholder).
class _Omit(str):
    pass


_OMIT = _Omit("__omit_place_holder__ansiroll")


class _FactKeyTemplate(str):
    """An authored mapping key that set_fact may evaluate."""


def _encode_bundle_mapping_keys(value):
    """Make JSON object keys while retaining scalar key types and fact-name trust."""
    paths = []

    def encode(current, path):
        if isinstance(current, dict):
            names = {str(key) for key in current if isinstance(key, str)}
            encoded, typed, templates = {}, {}, []
            for key, item in current.items():
                if isinstance(key, str):
                    name = str(key)
                    if isinstance(key, _FactKeyTemplate):
                        templates.append(name)
                else:
                    if key is not None and not isinstance(key, (int, float)):
                        raise TypeError("Unsupported bundle mapping key type %s" % type(key).__name__)
                    name = json.dumps(key)
                    while name in names:
                        name += "_"
                    names.add(name)
                    typed[name] = key
                encoded[name] = encode(item, (*path, name))
            if templates or typed:
                paths.append((path, templates, typed))
            return encoded
        if isinstance(current, (list, tuple)):
            return [encode(item, (*path, index)) for index, item in enumerate(current)]
        return current

    return encode(value, ()), paths


def _restore_bundle_mapping_keys(value, paths):
    # Restore inner mappings before changing the keys used to reach them.
    for path, keys, typed in paths:
        mapping = value
        for member in path:
            mapping = mapping[member]
        keys = set(keys)
        entries = {}
        for key, item in mapping.items():
            if key in typed:
                key = typed[key]
            elif key in keys:
                key = _FactKeyTemplate(key)
            entries[key] = item
        mapping.clear()
        mapping.update(entries)
    return value
_LOCALHOST_NAMES = ("localhost", "127.0.0.1", "::1")
_NO_CONDITIONAL_LIST = object()
_MISSING_VARS_FILE_INPUT = object()
_UNRESOLVED_SELECTOR_KEY = object()
_NO_LOOP_LABEL = object()


class _UnsafeTemplate(str):
    """A string value whose template-looking contents must remain literal."""


class _UntrustedConditionValue(str):
    """A `!unsafe` value retaining its provenance during condition checks."""


class _TrustedAsTemplateValue(str):
    """A string produced by set_fact and trusted for later templating."""


class _AuthoredNativeFactText(_TrustedAsTemplateValue):
    """A template member parsed from a literal in an authored set_fact argument."""


class _LegacyNativeText(str):
    """Legacy Core string filter output protected from native conversion."""


class _LegacyNativeUnsafeText(_LegacyNativeText, _UntrustedConditionValue):
    """String filter output retaining legacy unsafe provenance."""


class _TypePreservingLegacyNativeUnsafeText(_LegacyNativeUnsafeText):
    """Finalized unsafe output whose string operations retain the marker."""

    def __str__(self):
        return self

    def __iter__(self):
        return (type(self)(character) for character in str.__iter__(self))

    def __reversed__(self):
        return self[::-1]

    def __radd__(self, other):
        if not isinstance(other, str):
            return NotImplemented
        return type(self)(str.__add__(other, self))

    def __rmod__(self, other):
        if not isinstance(other, str):
            return NotImplemented
        return type(self)(str.__mod__(other, self))


def _preserve_legacy_unsafe_string_type(method):
    @wraps(method)
    def call(value, *args, **kwargs):
        result = method(value, *args, **kwargs)
        if isinstance(result, str):
            return type(value)(result)
        if isinstance(result, (list, tuple)):
            return type(result)(type(value)(part) for part in result)
        return result
    return call


for _legacy_string_method in (
        "__add__", "__format__", "__getitem__", "__mod__", "__mul__", "__repr__", "__rmul__",
        "capitalize", "casefold", "center", "expandtabs", "format", "format_map", "join", "ljust",
        "lower", "lstrip", "partition", "removeprefix", "removesuffix", "replace", "rjust", "rpartition",
        "rsplit", "rstrip", "split", "splitlines", "strip", "swapcase", "title", "translate", "upper", "zfill",
):
    if hasattr(str, _legacy_string_method):
        setattr(_TypePreservingLegacyNativeUnsafeText, _legacy_string_method,
                _preserve_legacy_unsafe_string_type(getattr(str, _legacy_string_method)))


def _legacy_native_text(value, unsafe=False):
    if not unsafe:
        return _LegacyNativeText(value)
    if _legacy_unsafe_preserves_type():
        return _TypePreservingLegacyNativeUnsafeText(value)
    return (_LegacyNativeUnsafeText if _core_at_least(2, 11) else _UntrustedConditionValue)(value)


class _LegacyPlainLookupText(_UntrustedConditionValue):
    """Plain legacy lookup text for type tests, with untrusted provenance."""


class _UnsafeText(str):
    """Text that must never be templated again.

    Mirrors Ansible: module results, facts, lookup output and the output of a
    render are data, not templates (AnsibleUnsafeText before 2.19, a missing
    TrustedAsTemplate tag since).  Only strings that look like templates are
    wrapped, so ordinary values keep their plain ``str`` type."""


# Strings the templater returns verbatim.
_NO_TEMPLATE = (_UnsafeText, _UnsafeTemplate, _UntrustedConditionValue)


class _RegisteredResult(dict):
    """A module result bound to its task's register."""

    def __init__(self, data, current):
        super().__init__(data)
        self.current = current


class _IncludedVars(dict):
    """Controller-loaded include_vars definitions carried in a task result."""


def _decode_included_var(value):
    if isinstance(value, dict):
        if set(value) == {"__ansiroll_unsafe__"}:
            return _UntrustedConditionValue(value["__ansiroll_unsafe__"])
        return {key: _decode_included_var(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_decode_included_var(item) for item in value]
    return value


def _looks_templated(value, *, comments=False):
    return isinstance(value, str) and ("{{" in value or "{%" in value or comments and "{#" in value)


def _looks_setup_template(value):
    return isinstance(value, str) and (
        _looks_templated(value) or "{#" in value or value.startswith("#jinja2:") and _core_at_least(2, 15, 2))


def _legacy_setup_template_parts(source, env, warn=lambda _message: None):
    env = env.overlay()
    env.keep_trailing_newline = False
    env.trim_blocks = True
    if source.startswith("#jinja2:"):
        source, options, _ = _template_file_options(source, {}, warn)
        for name, value in options:
            setattr(env, name, value)
    if "\\" in source and _has_template_delimiter(source, env) and env.variable_start_string in source:
        parts = []
        in_variable = False
        for _, kind, token in env.lex(env.preprocess(source)):
            if kind in ("variable_begin", "variable_end"):
                in_variable = kind == "variable_begin"
            parts.append(token.replace("\\", "\\\\") if in_variable and kind == "string" else token)
        source = "".join(parts)
    return source, env


def _has_template_delimiter(source, env):
    delimiters = (env.variable_start_string, env.block_start_string, env.comment_start_string)
    if any(not isinstance(delimiter, str) or not delimiter for delimiter in delimiters):
        raise ValueError("template opening delimiters must be non-empty strings")
    return any(delimiter in source for delimiter in delimiters)


def _selector_local_values(names, bindings, variables=None):
    """Resolve scalar assignments using the bindings visible at their definition."""
    unknown = _UNRESOLVED_SELECTOR_KEY
    nodes = jinja2.nodes
    cache = {}

    def resolve(sources, depth):
        if len(sources) != 1 or depth >= 64:
            return unknown
        source, = sources
        if isinstance(source, nodes.Const):
            return _selector_literal(source.value)
        if not isinstance(source, (nodes.Name, nodes.Call)):
            return unknown
        key = id(source)
        if key not in cache:
            scope = bindings.get(key, {})

            def resolve_name(node):
                if node.name in scope:
                    return resolve(scope[node.name], depth + 1)
                if variables is not None:
                    return _selector_vars_key(node, variables, ())
                return unknown

            value = _selector_vars_key(source, variables or {}, resolve_name=resolve_name)
            cache[key] = (_selector_literal(value)
                          if isinstance(value, (str, int, float, bool, type(None))) else unknown)
        return cache[key]

    return {name: resolve(sources, 0) for name, sources in names.items()}


def _selector_literal(value):
    return _UnsafeText(value) if isinstance(value, str) else value


def _is_selector_string_call(node):
    nodes = jinja2.nodes
    return (isinstance(node, nodes.Call) and isinstance(node.node, nodes.Getattr)
            and node.node.attr in _GATHER_STRING_METHODS and node.dyn_args is None and node.dyn_kwargs is None)


class _SelectorLoopValue:
    """A lexical loop binding and its position in the iterated value."""

    def __init__(self, iterable, path):
        self.iterable = iterable
        self.path = path


def _selector_scope(expression, variables, *, retain_mutable=False):
    nodes = jinja2.nodes
    bindings = {}
    unreachable = set()
    calls = []
    closure_reads = set()
    closure_nodes = set()
    external = frozenset({None})
    unknown_local = frozenset({_UNRESOLVED_SELECTOR_KEY})
    in_closure = False

    def target_names(target):
        if isinstance(target, nodes.Name):
            return {target.name}
        return {name.name for name in target.find_all(nodes.Name) if name.ctx != "load"}

    def branch_value(test, names):
        if retain_mutable or in_closure:
            variables_in_test = (test,) if isinstance(test, nodes.Name) else test.find_all(nodes.Name)
            if any(node.name not in names for node in variables_in_test):
                return None
        external_scalars = None if retain_mutable or in_closure else variables
        scope = {**variables, **_selector_local_values(names, bindings, external_scalars)} if names else variables
        value = _selector_vars_key(test, scope, (), template_variables=variables)
        return _selector_truth(value)

    def visit(node, names, top=None):
        nonlocal in_closure
        if in_closure:
            closure_nodes.add(id(node))
            if isinstance(node, nodes.Name) and node.ctx == "load" and None in names.get(node.name, external):
                closure_reads.add(node.name)
        if names:
            bindings[id(node)] = names.copy()
        if isinstance(node, nodes.Call):
            calls.append(node)
        context = names if top is None else top
        if isinstance(node, nodes.If):
            outcomes = []
            fallthrough = True
            for branch in (node, *node.elif_):
                if not fallthrough:
                    unreachable.add(id(branch))
                    continue
                visit(branch.test, names, top)
                test = branch_value(branch.test, names)
                if test is not False:
                    local = names.copy()
                    for child in branch.body:
                        visit(child, local, top)
                    outcomes.append(local)
                else:
                    unreachable.update(map(id, branch.body))
                if test is True:
                    fallthrough = False
            if fallthrough:
                local = names.copy()
                for child in node.else_:
                    visit(child, local, top)
                outcomes.append(local)
            else:
                unreachable.update(map(id, node.else_))
            # Keep the possible definitions, including the outer variable on
            # paths that leave a name unassigned.
            names.update({name: frozenset().union(*(outcome.get(name, external) for outcome in outcomes))
                          for name in set().union(*outcomes)})
            return
        if isinstance(node, nodes.CondExpr):
            visit(node.test, names, top)
            test = branch_value(node.test, names)
            for arm, selected in ((node.expr1, True), (node.expr2, False)):
                if arm is not None:
                    if test is None or test is selected:
                        visit(arm, names, top)
                    else:
                        unreachable.add(id(arm))
            return
        if isinstance(node, (nodes.And, nodes.Or)):
            visit(node.left, names, top)
            left = branch_value(node.left, names)
            short_circuit_on = isinstance(node, nodes.Or)
            if left is short_circuit_on:
                unreachable.add(id(node.right))
            else:
                visit(node.right, names, top)
            return
        if isinstance(node, nodes.For):
            visit(node.iter, names, top)
            local = {**names, **dict.fromkeys(target_names(node.target), unknown_local)}
            if _LEGACY_SETUP_TEMPLATE in variables:
                target = node.target
                if isinstance(target, nodes.Name):
                    local[target.name] = frozenset({_SelectorLoopValue(node.iter, ())})
                elif isinstance(target, nodes.Tuple):
                    for index, member in enumerate(target.items):
                        if isinstance(member, nodes.Name):
                            local[member.name] = frozenset({_SelectorLoopValue(node.iter, (index,))})
            if node.test is not None:
                visit(node.test, local.copy(), context)
            local["loop"] = unknown_local
            for child in node.body:
                visit(child, local, context)
            local = names.copy()
            for child in node.else_:
                visit(child, local, context)
            return
        if isinstance(node, nodes.With):
            for value in node.values:
                visit(value, names, top)
            targets = set().union(*(target_names(target) for target in node.targets))
            local = {**names, **dict.fromkeys(targets, unknown_local)}
            for child in node.body:
                visit(child, local, context)
            return
        local = names
        if isinstance(node, (nodes.Macro, nodes.CallBlock)):
            if isinstance(node, nodes.CallBlock):
                visit(node.call, names, top)
            # The closure can run after captured names are reassigned.
            # Keep their possible outer reads and avoid folding their values.
            captured = {name: sources | external for name, sources in names.items()}
            captured_context = {name: sources | external for name, sources in context.items()}
            was_in_closure, in_closure = in_closure, True
            for default in node.defaults:
                visit(default, captured, captured_context)
            parameters = {arg.name for arg in node.args} | {"caller", "kwargs", "varargs"}
            if isinstance(node, nodes.Macro):
                parameters.add(node.name)
            local = {**captured, **dict.fromkeys(parameters, unknown_local)}
            for child in node.body:
                visit(child, local, captured_context)
            in_closure = was_in_closure
            if isinstance(node, nodes.Macro):
                names[node.name] = unknown_local
            return
        elif isinstance(node, nodes.Block) and not node.scoped:
            local = context.copy()
        elif isinstance(node, (nodes.Block, nodes.Scope, nodes.FilterBlock, nodes.AssignBlock,
                               nodes.OverlayScope)):
            local = names.copy()
        for child in node.iter_child_nodes():
            visit(child, local, top if local is names else context)
        if (isinstance(node, nodes.Assign) and isinstance(node.target, nodes.Name)
                and (isinstance(node.node, (nodes.Name, nodes.Getattr, nodes.Getitem, nodes.Const))
                     or _is_selector_string_call(node.node)
                     or (_LEGACY_SETUP_TEMPLATE in variables
                         and (isinstance(node.node, (nodes.CondExpr, nodes.And, nodes.Or))
                              or _is_magic_vars_lookup(node.node, names) or _setup_mapping_call(node.node) is not None)))):
            names[node.target.name] = frozenset({node.node})
        elif isinstance(node, (nodes.Assign, nodes.AssignBlock)):
            names.update(dict.fromkeys(target_names(node.target), unknown_local))
        elif isinstance(node, nodes.Import):
            names[node.target] = unknown_local
        elif isinstance(node, nodes.FromImport):
            names.update(dict.fromkeys((name[1] if isinstance(name, tuple) else name for name in node.names),
                                       unknown_local))

    visit(expression, {})
    return bindings, unreachable, calls, closure_reads, closure_nodes


def _is_literal_vars_lookup(call):
    """Whether selector analysis can enumerate every variable read by a lookup."""
    nodes = jinja2.nodes
    return (
        isinstance(call.node, nodes.Name) and call.node.name in ("lookup", "query", "q")
        and call.dyn_args is None and call.dyn_kwargs is None and call.args
        and isinstance(call.args[0], nodes.Const)
        and call.args[0].value in ("vars", "ansible.builtin.vars", "ansible.legacy.vars")
        and all(isinstance(arg, nodes.Const) and isinstance(arg.value, str)
                and not _looks_templated(arg.value) and "{#" not in arg.value
                for arg in call.args[1:])
    )


def _is_magic_vars_lookup(node, names):
    return (isinstance(node, jinja2.nodes.Call) and _is_literal_vars_lookup(node)
            and len(node.args) == 2 and node.args[1].value == "vars"
            and None in names.get(node.node.name, (None,)))


def _setup_mapping_call(node):
    nodes = jinja2.nodes
    if not isinstance(node, nodes.Call) or node.dyn_args is not None or node.dyn_kwargs is not None:
        return None
    method = node.node
    if isinstance(method, nodes.Getattr) and not node.kwargs:
        if (method.attr in ("items", "values", "copy") and not node.args
                or method.attr == "get" and len(node.args) in (1, 2)):
            return method.node, method.attr
    if isinstance(method, nodes.Name) and method.name == "dict" and len(node.args) == 1:
        return node.args[0], "copy"
    return None


def _selector_input_paths(expression, remaining=(), variables=None, computed=None, unknown_lookup=None,
                          *, resolve_aliases=False, analysis=None, retain_mutable=False,
                          legacy_setup_vars=None, tracked_setup_calls=None):
    """Yield variable names and literal member paths read by a selector."""
    nodes = jinja2.nodes
    bindings, unreachable, _, closure_reads, closure_nodes = (
        analysis if analysis is not None else _selector_scope(expression, variables or {}))

    def resolve_key(node, aliases=None, *, lexical_only=False):
        local = bindings.get(id(node))
        template_variables = variables or {}
        scope = {} if lexical_only else template_variables
        if local:
            external_scalars = None if retain_mutable or id(node) in closure_nodes else scope
            scope = {**scope, **_selector_local_values(local, bindings, external_scalars)}
        return _selector_vars_key(node, scope, aliases, template_variables=template_variables)

    computed_member = object()
    all_values = object()
    iterated_value = object()

    def literal_index(node):
        if isinstance(node, nodes.Const) and isinstance(node.value, (str, int)):
            return node.value
        if (legacy_setup_vars is not None and isinstance(node, nodes.Neg)
                and isinstance(node.node, nodes.Const) and type(node.node.value) is int):
            return -node.node.value
        return _UNRESOLVED_SELECTOR_KEY

    def literal_projection(path):
        for index, member in enumerate(path):
            if member is computed_member or member is all_values or member is iterated_value:
                return path[:index]
        return path

    def unshadowed_builtin(node):
        name = node.node.name
        sources = bindings.get(id(node), {}).get(name, (None,))
        return len(sources) == 1 and None in sources and name not in (variables or {})

    def magic_vars_lookup(node, *, definite=False):
        return (legacy_setup_vars is not None and _is_magic_vars_lookup(node, bindings.get(id(node), {}))
                and (not definite or unshadowed_builtin(node)))

    def magic_vars_handles_errors(node):
        for keyword in node.kwargs:
            if keyword.key == "errors":
                mode = resolve_key(keyword.value, () if resolve_aliases else None, lexical_only=retain_mutable)
                return (mode in ("warn", "ignore") or mode is _UNRESOLVED_SELECTOR_KEY
                        or mode is _MISSING_VARS_FILE_INPUT)
        return False

    def magic_vars_key(node):
        # Keep literal local indexes even when controller values may change.
        key = literal_index(node)
        if key is _UNRESOLVED_SELECTOR_KEY:
            key = resolve_key(node, () if resolve_aliases else None, lexical_only=retain_mutable)
        if key is _UNRESOLVED_SELECTOR_KEY or key is _MISSING_VARS_FILE_INPUT:
            return computed_member
        return key if isinstance(key, (str, int)) else None

    def setup_mapping_call(node, *, definite=False):
        if legacy_setup_vars is None:
            return None
        call = _setup_mapping_call(node)
        if call is None:
            return None
        method = node.node
        if isinstance(method, nodes.Name):
            sources = bindings.get(id(node), {}).get(method.name, (None,))
            if None not in sources or (definite and not unshadowed_builtin(node)):
                return None
        return call

    def magic_vars_receiver(node, *, include_query=False, definite=False):
        if legacy_setup_vars is None:
            return False
        # A copy retains the mapping's source. An index can in turn select
        # that mapping from the one-element result of a vars query.
        pending = [(node, "either" if include_query else "mapping")]
        seen = set()
        found = False
        while pending:
            receiver, shape = pending.pop()
            key = (id(receiver), shape)
            if key in seen or id(receiver) in unreachable:
                continue
            seen.add(key)
            if (magic_vars_lookup(receiver, definite=definite)
                    and (shape != "mapping" or receiver.node.name == "lookup")):
                if not definite:
                    return True
                found = True
                continue
            if isinstance(receiver, nodes.Name):
                sources = bindings.get(id(receiver), {}).get(receiver.name, ())
                alternatives = [(source, shape) for source in sources]
            elif (shape != "sequence" and isinstance(receiver, nodes.Getitem)
                  and magic_vars_key(receiver.arg) in (0, -1, computed_member)):
                alternatives = [(receiver.node, "sequence")]
            elif isinstance(receiver, nodes.CondExpr):
                alternatives = [(arm, shape) for arm in (receiver.expr1, receiver.expr2)]
            elif isinstance(receiver, (nodes.And, nodes.Or)):
                truth = _selector_truth(resolve_key(receiver.left, lexical_only=retain_mutable))
                short_circuit = isinstance(receiver, nodes.Or)
                arms = ((receiver.left, receiver.right) if truth is None
                        else (receiver.left if truth is short_circuit else receiver.right,))
                alternatives = [(arm, shape) for arm in arms]
            else:
                copying = setup_mapping_call(receiver, definite=definite) if shape != "sequence" else None
                alternatives = [(copying[0], "mapping")] if copying is not None and copying[1] == "copy" else []
            if definite and not alternatives:
                return False
            pending.extend(alternatives)
        return found

    def magic_vars_access(node):
        call = setup_mapping_call(node)
        if call is not None and magic_vars_receiver(call[0]):
            return call
        return None

    pending = [(expression, ())]
    if remaining and len(expression.body) == 1 and isinstance(expression.body[0], nodes.Output):
        outputs = [node for node in expression.body[0].nodes
                   if not isinstance(node, nodes.TemplateData) or node.data.strip()]
        if len(outputs) == 1:
            pending = [(outputs[0], remaining)]
    visited = set()
    while pending:
        node, suffix = pending.pop()
        if id(node) in unreachable or (id(node), suffix) in visited:
            continue
        visited.add((id(node), suffix))
        if isinstance(node, _SelectorLoopValue):
            pending.append((node.iterable, (iterated_value, *node.path, *suffix)))
            continue
        if (isinstance(node, nodes.Assign) and isinstance(node.target, nodes.Name)
                and node.target.name not in closure_reads):
            access = magic_vars_access(node.node)
            if (isinstance(node.node, (nodes.Name, nodes.Getattr, nodes.Getitem))
                    or access is not None and access[1] in ("copy", "get")
                    or isinstance(node.node, (nodes.CondExpr, nodes.And, nodes.Or))
                    and magic_vars_receiver(node.node, include_query=True)):
                # Resolving the assignment reads the binding. Members of a
                # lazy mapping are read only where the alias is used.
                pending.append((node.node, (None, "defined")))
                continue
        if isinstance(node, nodes.CondExpr):
            pending.append((node.test, ()))
            pending.extend((arm, suffix) for arm in (node.expr1, node.expr2) if arm is not None)
            continue
        if isinstance(node, (nodes.And, nodes.Or)):
            pending.extend(((node.left, suffix), (node.right, suffix)))
            if suffix and suffix != (None,):
                # A branch can change even when the projected member stays absent.
                pending.append((node.left, (None,)))
            continue
        if suffix and isinstance(node, nodes.Filter) and node.name in ("default", "d"):
            args = _selector_default_arguments(node)
            if args is not None:
                boolean_node = args.get("boolean")
                boolean = resolve_key(boolean_node, ()) if boolean_node is not None else False
                control = (None, "defined") if _selector_truth(boolean) is False else (None,)
                pending.append((node.node, control))
                if boolean_node is not None:
                    pending.append((boolean_node, ()))
                fallback = args.get("default_value")
                use_fallback = None if retain_mutable else _selector_default_uses_fallback(
                    resolve_key(node.node, ()), boolean)
                if use_fallback is not True:
                    pending.append((node.node, suffix))
                if fallback is not None and (use_fallback is not False or
                                             resolve_key(fallback, ()) is _UNRESOLVED_SELECTOR_KEY):
                    # Jinja still evaluates the argument. A known mapping only
                    # reads one of its members if it is the selected operand.
                    pending.append((fallback, suffix))
                continue
            pending.append((node.node, suffix))
            pending.extend((value, suffix if index == 0 else ()) for index, value in enumerate(node.args))
            pending.extend((kw.value, suffix if kw.key == "default_value" else ()) for kw in node.kwargs)
            pending.extend((value, ()) for value in (node.dyn_args, node.dyn_kwargs) if value is not None)
            continue
        if (isinstance(node, nodes.Call) and isinstance(node.node, nodes.Name)
                and node.node.name in ("lookup", "query", "q") and not magic_vars_lookup(node)):
            pending.extend((child, ()) for child in node.iter_child_nodes() if child is not node.node)
            plugin = resolve_key(node.args[0]) if node.args else None
            vars_lookup = plugin in ("vars", "ansible.builtin.vars", "ansible.legacy.vars")
            if unknown_lookup is not None and (not isinstance(plugin, str) or vars_lookup and node.dyn_args is not None):
                unknown_lookup.add("vars")
            if vars_lookup:
                for term in node.args[1:]:
                    key = resolve_key(term)
                    if isinstance(key, str):
                        yield key, ()
                    elif unknown_lookup is not None:
                        unknown_lookup.add("vars")
            continue
        access = magic_vars_access(node)
        if access is not None:
            receiver, operation = access
            if (tracked_setup_calls is not None and setup_mapping_call(node, definite=True) is not None
                    and magic_vars_receiver(receiver, definite=True)):
                tracked_setup_calls.add(id(node))
            if operation == "get":
                pending.append((receiver, (magic_vars_key(node.args[0]), *suffix)))
            else:
                # Evaluating a mapping method reads the root values. A
                # loop can additionally read members of each returned value.
                pending.append((receiver, (all_values, None)))
                if operation in ("items", "values") and suffix and suffix[0] is iterated_value:
                    member_path = suffix[1:]
                    if operation == "values":
                        pending.append((receiver, (all_values, *member_path)))
                    elif not member_path or member_path[0] in (1, -1, computed_member):
                        pending.append((receiver, (all_values, *member_path[1:])))
                if operation == "copy" and suffix:
                    overrides = {keyword.key: keyword.value for keyword in node.kwargs}
                    if suffix[0] in overrides:
                        pending.append((overrides[suffix[0]], suffix[1:]))
                    else:
                        pending.append((receiver, suffix))
                        if suffix[0] is computed_member:
                            pending.extend((value, suffix[1:]) for value in overrides.values())
            pending.extend((child, ()) for child in node.iter_child_nodes()
                           if child is not node.node and child is not receiver)
            continue
        if isinstance(node, nodes.Call) and isinstance(node.node, nodes.Getattr):
            pending.append((node.node.node, ()))
            pending.extend((child, ()) for child in node.iter_child_nodes() if child is not node.node)
            continue
        root = node
        path = []
        while isinstance(root, (nodes.Getattr, nodes.Getitem)):
            if isinstance(root, nodes.Getattr):
                path.append(root.attr)
            else:
                index = literal_index(root.arg)
                if index is not _UNRESOLVED_SELECTOR_KEY:
                    path.append(index)
                    root = root.node
                    continue
                vars_access = isinstance(root.node, nodes.Name) and root.node.name == "vars"
                if vars_access and computed is not None:
                    computed.add("vars")
                pending.append((root.arg, ()))
                if magic_vars_receiver(root.node, include_query=True):
                    path.append(magic_vars_key(root.arg))
                    root = root.node
                    continue
                if retain_mutable and not vars_access:
                    # An override can select a different member. Scan every
                    # member of this receiver for the aliases it may need.
                    pending.append((root.node, ()))
                    root = None
                    break
                key = resolve_key(root.arg, () if resolve_aliases else None)
                if not isinstance(key, str if vars_access else (str, int)):
                    if vars_access and unknown_lookup is not None:
                        unknown_lookup.add("vars")
                    if vars_access and (computed is not None or unknown_lookup is not None):
                        root = None
                    break
                path.append(key)
            root = root.node
        if root is None:
            continue
        if isinstance(root, nodes.Name) and root.ctx == "load":
            path = tuple(reversed(path)) + suffix
            local = bindings.get(id(root), {}).get(root.name, ())
            pending.extend((source, path) for source in local
                           if isinstance(source, (nodes.Name, nodes.Getattr, nodes.Getitem, _SelectorLoopValue,
                                                  nodes.CondExpr, nodes.And, nodes.Or))
                           or magic_vars_lookup(source) or magic_vars_access(source) is not None)
            if local and None not in local:
                continue
            # A branch can also bind an ordinary mapping. Keep its original
            # dependency scan without a magic-vars projection marker.
            path = literal_projection(path)
            if root.name == "vars" and path and isinstance(path[0], str):
                yield path[0], path[1:]
            else:
                yield root.name, path
        elif magic_vars_lookup(root):
            for argument in (*root.args[1:], *(kw.value for kw in root.kwargs)):
                pending.append((argument, ()))
            if magic_vars_handles_errors(root):
                # Recovery modes evaluate the whole mapping inside the lookup.
                yield from ((name, ()) for name in legacy_setup_vars)
            path = tuple(reversed(path)) + suffix
            if path and (path[0] in (0, -1)
                         or root.node.name != "lookup" and path[0] is computed_member):
                # A successful index into this one-element result can only
                # select the mapping.
                path = path[1:]
            elif root.node.name != "lookup":
                continue
            if path and path[0] is all_values:
                yield from ((name, literal_projection(path[1:])) for name in legacy_setup_vars)
            elif path and path[0] is computed_member:
                if unknown_lookup is not None:
                    unknown_lookup.add("vars")
                yield from ((name, literal_projection(path[1:])) for name in legacy_setup_vars)
            elif path and isinstance(path[0], str):
                yield path[0], literal_projection(path[1:])
        elif path and (isinstance(root, (nodes.CondExpr, nodes.And, nodes.Or))
                       or isinstance(root, nodes.Filter) and root.name in ("default", "d")
                       or magic_vars_access(root) is not None):
            pending.append((root, tuple(reversed(path)) + suffix))
        else:
            pending.extend((child, ()) for child in node.iter_child_nodes())


def _selector_truth(value):
    if isinstance(value, (str, bool, int, float, type(None), dict, list, tuple)):
        return bool(value)
    return None


def _selector_default_arguments(node):
    if node.dyn_args is not None or node.dyn_kwargs is not None or len(node.args) > 2:
        return None
    parameters = ("default_value", "boolean")
    arguments = dict(zip(parameters, node.args))
    for keyword in node.kwargs:
        if keyword.key not in parameters or keyword.key in arguments:
            return None
        arguments[keyword.key] = keyword.value
    return arguments


def _selector_default_uses_fallback(value, boolean):
    if value is _MISSING_VARS_FILE_INPUT:
        return True
    if value is _UNRESOLVED_SELECTOR_KEY:
        return None
    boolean = _selector_truth(boolean)
    if boolean is False:
        return False
    truth = _selector_truth(value)
    return not truth if boolean is True and truth is not None else None


def _selector_vars_key(node, variables, aliases=None, *, template_variables=None, resolve_name=None):
    """Resolve known values without running template plugins."""
    if template_variables is None:
        template_variables = variables

    def resolve(child):
        return _selector_vars_key(child, variables, aliases, template_variables=template_variables,
                                  resolve_name=resolve_name)

    unknown = _UNRESOLVED_SELECTOR_KEY
    missing = _MISSING_VARS_FILE_INPUT
    if isinstance(node, jinja2.nodes.Const):
        return node.value
    if isinstance(node, jinja2.nodes.CondExpr):
        truth = _selector_truth(resolve(node.test))
        if truth is not None:
            return resolve(node.expr1 if truth else node.expr2)
    if isinstance(node, (jinja2.nodes.And, jinja2.nodes.Or)):
        left = resolve(node.left)
        truth = _selector_truth(left)
        if truth is not None:
            short_circuit_on = isinstance(node, jinja2.nodes.Or)
            if truth is short_circuit_on:
                return left
            return resolve(node.right)
    if isinstance(node, jinja2.nodes.Not):
        truth = _selector_truth(resolve(node.node))
        if truth is not None:
            return not truth
    if isinstance(node, jinja2.nodes.Name):
        if resolve_name is not None:
            return resolve_name(node)
        value = variables.get(node.name, missing)
        if value is None or value is missing:
            return value
        if isinstance(value, dict) and value.keys() == {"__ansiroll_unsafe__"}:
            return _selector_literal(value["__ansiroll_unsafe__"])
        legacy_setup = _LEGACY_SETUP_TEMPLATE in template_variables
        looks_templated = _looks_setup_template if legacy_setup else _looks_templated
        if isinstance(value, str) and (not looks_templated(value) or isinstance(value, _NO_TEMPLATE)):
            return value
        if isinstance(value, (int, float, dict, list, tuple)):
            return value
        if aliases is not None and len(aliases) < 64 and node.name not in aliases and isinstance(value, str):
            env = jinja2.Environment()
            try:
                if legacy_setup:
                    source, env = _legacy_setup_template_parts(value, env)
                else:
                    inner = _bare_template_expression(value)
                    source = "{{ " + inner + " }}" if inner is not None else None
                body = env.parse(source).body if source is not None else ()
            except (jinja2.TemplateSyntaxError, ValueError, SyntaxError, TypeError):
                return unknown
            if body:
                if len(body) == 1 and isinstance(body[0], jinja2.nodes.Output) and len(body[0].nodes) == 1:
                    rendered = _selector_vars_key(body[0].nodes[0], template_variables, (*aliases, node.name))
                    if rendered is missing and legacy_setup:
                        config = template_variables.get("__ansiroll_controller_config", {})
                        if config.get("DEFAULT_UNDEFINED_VAR_BEHAVIOR") is False:
                            return _selector_literal(value)
                    if legacy_setup:
                        if rendered is None and (_legacy_non_native(template_variables)
                                                 or _legacy_setup_literal_input(value, template_variables) is None):
                            return _legacy_setup_null_value(value, template_variables)
                        if value != value.strip():
                            return unknown
                        if isinstance(rendered, str):
                            if _legacy_non_native(template_variables):
                                return _convert_legacy_setup_text(rendered)
                            return _finalize_legacy_native_text(rendered, value)
                    return _rendered_number(rendered, value, template_variables)
    if isinstance(node, jinja2.nodes.Compare):
        # Delegate each comparison of known scalars to Jinja's own operator
        # semantics. Evaluate chained operands only when needed.
        left = resolve(node.expr)
        for operand in node.ops:
            right = resolve(operand.expr)
            if not all(isinstance(value, (str, bool, int, float, type(None))) for value in (left, right)):
                return unknown
            compare = jinja2.nodes.Compare(
                jinja2.nodes.Const(left), [jinja2.nodes.Operand(operand.op, jinja2.nodes.Const(right))])
            compare.set_environment(node.environment)
            try:
                if not compare.as_const():
                    return False
            except jinja2.nodes.Impossible:
                return unknown
            left = right
        return True
    if _is_selector_string_call(node):
        value = resolve(node.node.node)
        args = [resolve(arg) for arg in node.args]
        kwargs = {kw.key: resolve(kw.value) for kw in node.kwargs}
        if isinstance(value, str) and all(arg is not unknown and arg is not missing
                                          for arg in (*args, *kwargs.values())):
            try:
                return getattr(str, node.node.attr)(value, *args, **kwargs)
            except (TypeError, ValueError, OverflowError):
                return unknown
    if isinstance(node, jinja2.nodes.Getitem):
        value = resolve(node.node)
        index = resolve(node.arg)
        if isinstance(value, (str, list)) and isinstance(index, int) and -len(value) <= index < len(value):
            return value[index]
    if isinstance(node, jinja2.nodes.Filter) and node.name in ("default", "d"):
        arguments = _selector_default_arguments(node)
        if arguments is None:
            return unknown
        value = resolve(node.node)
        boolean = resolve(arguments["boolean"]) if "boolean" in arguments else False
        fallback = _selector_default_uses_fallback(value, boolean)
        if fallback is True:
            return resolve(arguments["default_value"]) if "default_value" in arguments else ""
        return value if fallback is False else unknown
    if isinstance(node, jinja2.nodes.Filter) and node.name in ("lower", "upper", "trim"):
        if not (node.args or node.kwargs or node.dyn_args or node.dyn_kwargs):
            value = resolve(node.node)
            if isinstance(value, str):
                method = "strip" if node.name == "trim" else node.name
                return getattr(value, method)()
    if (isinstance(node, jinja2.nodes.Filter) and node.name == "replace"
            and not (node.kwargs or node.dyn_args or node.dyn_kwargs) and len(node.args) in (2, 3)):
        value = resolve(node.node)
        old, new = map(resolve, node.args[:2])
        count = resolve(node.args[2]) if len(node.args) == 3 else -1
        if all(isinstance(part, str) for part in (value, old, new)) and isinstance(count, int):
            try:
                return str.replace(value, old, new, count)
            except OverflowError:
                return unknown
    if isinstance(node, jinja2.nodes.Concat):
        parts = list(map(resolve, node.nodes))
        if all(isinstance(part, str) for part in parts):
            return "".join(parts)
    return unknown


def _literal_vars_input(value):
    if isinstance(value, dict) and value.keys() == {"__ansiroll_unsafe__"}:
        text = value["__ansiroll_unsafe__"]
        if isinstance(text, str) and not _looks_templated(text):
            return str(text)
    if isinstance(value, _NO_TEMPLATE) and not _looks_templated(value):
        return str(value)
    return value


def _raw_include_input(value):
    if isinstance(value, (_PlayVarTemplate, _TaskVarTemplate)):
        return str(value)
    if isinstance(value, (_LazyTplDict, _LazyTplList)):
        return value._raw
    return value


def _vars_input_at(scope, name, path, *, raw_containers=False):
    value = scope.get(name, _MISSING_VARS_FILE_INPUT)
    for member in path:
        if raw_containers:
            value = _raw_include_input(value)
        value = _literal_vars_input(value)
        if member is None:
            # None marks a branch choice rather than a member lookup.
            if _looks_templated(value) and not isinstance(value, _NO_TEMPLATE):
                return value
            if path[-1] == "defined":
                return value is not _MISSING_VARS_FILE_INPUT
            truth = _selector_truth(value)
            return value if truth is None else truth
        if isinstance(value, dict):
            if value.keys() in ({"__ansiroll_unsafe__"}, {"__ansiroll_vault__"}):
                break
            value = value.get(member, _MISSING_VARS_FILE_INPUT)
        elif (_looks_templated(value) and not isinstance(value, _NO_TEMPLATE)):
            # The dependency scan also records the projection through this source.
            return value
        elif isinstance(value, (list, tuple, str)) and isinstance(member, int):
            value = value[member] if -len(value) <= member < len(value) else _MISSING_VARS_FILE_INPUT
        else:
            # An unsupported projection must not hide a changed input.
            return value
    return value


def _same_vars_input(left, right):
    left, right = _literal_vars_input(left), _literal_vars_input(right)
    if left is right:
        return True
    if type(left) is not type(right):
        return False
    if isinstance(left, dict):
        return len(left) == len(right) and all(
            _same_vars_input(a, b) for a, b in zip(left.items(), right.items()))
    if isinstance(left, (list, tuple)):
        return len(left) == len(right) and all(_same_vars_input(a, b) for a, b in zip(left, right))
    return left == right


def _include_input_at(scope, name, path):
    return _raw_include_input(_vars_input_at(scope, name, path, raw_containers=True))


def _clear_vars_file_blocks(blocked, mapping, merge_hashes):
    """Record which members a guaranteed assignment replaces."""
    for key in blocked.keys() & mapping.keys():
        value = mapping[key]
        if not merge_hashes or not _vars_hash_mapping(value):
            del blocked[key]
            continue
        pending = [(value, ())]
        replacements = set(blocked[key])
        while pending:
            member, path = pending.pop()
            if _vars_hash_mapping(member):
                pending.extend((entry, (*path, name)) for name, entry in member.items())
            else:
                replacements.add(path)
        blocked[key] = frozenset(replacements)


def _vars_file_reads_blocked(blocked, inputs):
    return any(name in blocked and not any(path[:len(prefix)] == prefix for prefix in blocked[name])
               for name, path in inputs)


def _selector_projection_cycle(origin, path, ancestors):
    for previous_origin, previous in ancestors:
        if previous_origin != origin:
            continue
        if previous == path:
            return True
        if len(path) <= len(previous):
            continue
        # Growth in the same branch can keep inserting components without
        # ever consuming the tail. A different branch may still terminate.
        tail = previous[1:]
        if not previous or (path[0] == previous[0] and (not tail or path[-len(tail):] == tail)):
            return True
    return False


def _selector_template_sources(value, path=(), *, include_members=True, legacy_setup=False):
    """Yield each required template with its remaining path and its location in the input."""
    looks_templated = _looks_setup_template if legacy_setup else _looks_templated
    for index, key in enumerate(path):
        if looks_templated(value) and not isinstance(value, _NO_TEMPLATE):
            yield value, path[index:], path[:index]
            return
        if key is None:
            return
        if isinstance(value, dict):
            if value.keys() in ({"__ansiroll_unsafe__"}, {"__ansiroll_vault__"}):
                return
            value = value.get(key)
        elif isinstance(value, (list, tuple)) and isinstance(key, int) and -len(value) <= key < len(value):
            value = value[key]
        else:
            return
    pending = [(value, path)]
    seen = set()
    while pending:
        value, location = pending.pop()
        if isinstance(value, (dict, list, tuple)):
            if not include_members:
                continue
            if id(value) in seen:
                continue
            seen.add(id(value))
            if isinstance(value, dict):
                if value.keys() in ({"__ansiroll_unsafe__"}, {"__ansiroll_vault__"}):
                    continue
                pending.extend((item, (*location, key)) for key, item in value.items())
            else:
                pending.extend((item, (*location, index)) for index, item in enumerate(value))
        elif looks_templated(value) and not isinstance(value, _NO_TEMPLATE):
            yield value, (), location


def _vars_file_glob_covers(pattern, name):
    """Match the same path components as glob.glob, without filesystem reads."""
    from fnmatch import fnmatchcase

    parts = name.split(os.path.sep)
    patterns = pattern.split(os.path.sep)
    return len(parts) == len(patterns) and all(
        (part or not segment) and (not part.startswith(".") or segment.startswith("."))
        and fnmatchcase(part, segment)
        for part, segment in zip(parts, patterns)
    )


def _mark_unsafe_key(key, **options):
    return key if isinstance(key, _FactKeyTemplate) else _mark_unsafe(key, **options)


def _mark_unsafe(value, _seen=None, preserve_included_vars=False, condition_text=False,
                 preserve_views=False, preserve_lookup_hostvars=False, reject_vault=False,
                 preserve_native_text=False, *, fail_on_undefined=False, resolve_setup_vars=False):
    """Deep-copy `value`, marking template-looking strings as never-templated."""
    if fail_on_undefined and _is_undef(value):
        value._fail_with_undefined_error()
    if preserve_lookup_hostvars and isinstance(value, _LookupHostVars):
        return value
    if isinstance(value, _PlayVarView) and value._resolve_setup_vars and not resolve_setup_vars:
        return value
    if preserve_included_vars and isinstance(value, _IncludedVars):
        return value
    if preserve_views and isinstance(value, (_LazyTplDict, _LazyTplList, _LazyTplTuple, _PlayVarView)):
        return value
    if reject_vault and isinstance(value, dict) and dict.keys(value) == {"__ansiroll_vault__"}:
        raise ValueError("The variable contains an undecryptable variable")
    if isinstance(value, _LegacyNativeText):
        return _legacy_native_text(value, unsafe=True) if condition_text and not preserve_native_text else value
    if isinstance(value, (_AuthoredNativeFactText, _Omit)):
        return value
    if isinstance(value, str):
        if condition_text and not isinstance(value, _TrustedAsTemplateValue):
            if condition_text is _LegacyPlainLookupText and type(value) in (str, _LegacyPlainLookupText):
                return _LegacyPlainLookupText(value)
            return _UntrustedConditionValue(value)
        if _looks_templated(value, comments=True) and not isinstance(value, _NO_TEMPLATE):
            return _UnsafeText(value)
        return value
    if isinstance(value, (dict, list, tuple, _LazyMappingEntries, _RawSnapshotMapping, _RawSnapshotList)):
        if _seen is None:
            _seen = {}
        # Keep source containers alive because lazy views create temporary
        # wrappers whose object IDs could be reused during this traversal.
        if id(value) in _seen:
            return _seen[id(value)][1]
        if isinstance(value, (dict, _RawSnapshotMapping)):
            out = {}
            _seen[id(value)] = (value, out)
            # Lazy views render on access; plain containers are read raw.
            if (fail_on_undefined and isinstance(value, (_LazyTplDict, _PlayVarView, _RawSnapshotMapping))
                    or reject_vault and isinstance(value, _LazyTplDict)):
                items = ((key, value[key]) for key in value)
            elif isinstance(value, (_LazyTplDict, _PlayVarView, _RawSnapshotMapping)):
                items = value.items()
            else:
                items = dict.items(value)
            for key, item in items:
                marked_key = _mark_unsafe_key(
                    key, _seen=_seen, condition_text=condition_text, preserve_views=preserve_views,
                    reject_vault=reject_vault, preserve_native_text=preserve_native_text,
                    fail_on_undefined=fail_on_undefined)
                out[marked_key] = _mark_unsafe(item, _seen, preserve_included_vars, condition_text, preserve_views,
                                               preserve_lookup_hostvars, reject_vault, preserve_native_text,
                                               fail_on_undefined=fail_on_undefined)
            return out
        if isinstance(value, (list, _LazyMappingEntries, _RawSnapshotList)):
            out = []
            _seen[id(value)] = (value, out)
            items = iter(value) if isinstance(value, (_LazyTplList, _LazyMappingEntries, _RawSnapshotList)) else list.__iter__(value)
            out.extend(_mark_unsafe(v, _seen, preserve_included_vars, condition_text, preserve_views,
                                    preserve_lookup_hostvars, reject_vault, preserve_native_text,
                                    fail_on_undefined=fail_on_undefined) for v in items)
            return out
        return tuple(_mark_unsafe(v, _seen, preserve_included_vars, condition_text, preserve_views,
                                  preserve_lookup_hostvars, reject_vault, preserve_native_text,
                                  fail_on_undefined=fail_on_undefined) for v in value)
    return value


def _registered_result(task, result, current=True):
    action = (task.get("action") or "").rsplit(".", 1)[-1]
    result = _result_with_module_fields(result)
    if action == "synchronize":
        result = _without_delegated_metadata(result)
    return _RegisteredResult(
        _mark_unsafe(result, preserve_included_vars=action == "include_vars", condition_text=True,
                     preserve_native_text=action in ("set_fact", "include_vars", "include_tasks", "include_role")),
        current)


def _without_delegated_metadata(result):
    cleaned = {key: value for key, value in result.items() if key != "_ansible_delegated_vars"}
    if isinstance(cleaned.get("results"), list):
        cleaned["results"] = [_without_delegated_metadata(item) if isinstance(item, dict) else item
                              for item in cleaned["results"]]
    return cleaned


def _decode_frozen_value(value):
    """Decode a value from the compiler's frozen-vars section."""
    if isinstance(value, dict):
        if "native_text" in value:
            return _legacy_native_text(*value["native_text"])
        if "mapping" in value:
            return {_decode_frozen_value(k): _decode_frozen_value(v)
                    for k, v in value["mapping"]}
        if "tuple" in value:
            return tuple(_decode_frozen_value(v) for v in value["tuple"])
        if "text" in value:
            return _UnsafeText(value["text"])
        if "untrusted" in value:
            return _UntrustedConditionValue(value["untrusted"])
    if isinstance(value, list):
        return [_decode_frozen_value(v) for v in value]
    return value


def _trust_set_fact_value(value):
    if isinstance(value, _LegacyNativeUnsafeText):
        return _legacy_native_text(value, unsafe=True)
    if isinstance(value, (_FactKeyTemplate, _LegacyNativeText, _AuthoredNativeFactText) + _NO_TEMPLATE):
        return value
    if isinstance(value, str):
        return _TrustedAsTemplateValue(value)
    if isinstance(value, dict):
        return {
            _trust_set_fact_value(k): _trust_set_fact_value(v)
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [_trust_set_fact_value(v) for v in value]
    if isinstance(value, tuple):
        return tuple(_trust_set_fact_value(v) for v in value)
    return value


# Overlay key holding variables that outrank set_fact/register: include
# params, include loop vars and rescue magic vars (VariableManager.get_vars
# merges include params after the nonpersistent fact cache).
_HIGH_VARS_KEY = "__ansiroll_high_vars__"
_INCLUDE_PARAMS_KEY = "__ansiroll_include_params__"
_RESCUE_FACT_NAMES = frozenset(("ansible_failed_task", "ansible_failed_result"))

# Core 2.21 imports these fields from action output into its structured result.
# Export-only fields become structured only when the executor writes them.
_ACTION_RESULT_FIELDS = frozenset((
    "changed", "failed", "unreachable", "skipped", "warnings", "deprecations",
    "ansible_facts", "exception", "finished", "msg", "rc", "diff",
    "ansible_job_id", "ansible_stats", "_ansible_no_log",
    "_ansible_verbose_always", "_ansible_verbose_override",
))


class _ExecutorResult(dict):
    def __init__(self, result, executor_fields=(), *, callback_diagnostics=None):
        super().__init__(result)
        self.executor_fields = set(executor_fields)
        self.module_fields = {}
        self.callback_diagnostics = callback_diagnostics

    def set_executor_field(self, key, value):
        if key in self and key not in self.executor_fields and _core_at_least(2, 21):
            self.module_fields[key] = self[key]
        self[key] = value
        self.executor_fields.add(key)


def _result_with_module_fields(result):
    module_fields = getattr(result, "module_fields", None)
    return {**result, **module_fields} if module_fields else result


def _public_loop_metadata(extended):
    # Neighboring items can have a different no_log setting, including
    # iterations whose no_log has yet to be evaluated.
    return {key: value for key, value in extended.items()
            if key not in ("allitems", "previtem", "nextitem")}


class _LoopItem:
    def __init__(self, name, value, index_name, index, extended):
        self.name = name
        self.value = value
        self.index_name = index_name
        self.index = index
        self.extended = extended

    def variables(self, *, for_result=False):
        if _core_at_least(2, 21):
            out = {"ansible_loop_var": self.name}
            # UnifiedTaskResult exports the configured index name before the
            # item binding. TaskContext adds it after the item binding.
            if for_result and self.index_name:
                out["ansible_index_var"] = self.index_name
            if not for_result or self.value is not None:
                out[self.name] = self.value
            if self.index_name:
                if not for_result:
                    out["ansible_index_var"] = self.index_name
                out[self.index_name] = self.index
        else:
            out = {self.name: self.value, "ansible_loop_var": self.name}
            if self.index_name:
                out[self.index_name] = self.index
                out["ansible_index_var"] = self.index_name
        if self.extended is not None:
            out["ansible_loop"] = self.extended
        return out

    def public(self):
        if self.extended is None:
            return self
        return _LoopItem(self.name, self.value, self.index_name, self.index,
                         _public_loop_metadata(self.extended))


class _LoopItemResult(dict):
    def __init__(self, result, extended, *, callback_diagnostics=None, diagnostic_bindings=()):
        super().__init__(result)
        self.extended = extended if self.get("ansible_loop") is extended else None
        self.callback_diagnostics = callback_diagnostics
        self.diagnostic_bindings = diagnostic_bindings


def _loop_item_result(result, item):
    bindings = item.variables(for_result=True)
    executor_fields = getattr(result, "executor_fields", ())
    module_fields = getattr(result, "module_fields", {})
    if not _core_at_least(2, 21):
        projected = {**result, **bindings}
        projected.update({key: result[key] for key in ("failed", "msg") if key in executor_fields})
        if "_ansible_item_label" in result:
            projected["_ansible_item_label"] = result["_ansible_item_label"]
    else:
        bindings = {key: value for key, value in bindings.items()
                    if key not in result or key in _ACTION_RESULT_FIELDS or key in executor_fields}
        projected = {**result, **bindings, **module_fields}
    diagnostics = getattr(result, "callback_diagnostics", None)
    diagnostic_bindings = ()
    if diagnostics:
        diagnostic_bindings = tuple(key for key in ("exception", "warnings", "deprecations")
                                    if key in bindings and key not in module_fields)
    return _LoopItemResult(projected, item.extended, callback_diagnostics=diagnostics,
                           diagnostic_bindings=diagnostic_bindings)


def _public_loop_result(result):
    entries = result.get("results")
    if not isinstance(entries, list) or not any(getattr(entry, "extended", None) for entry in entries):
        return result
    return {**result, "results": [
        {**entry, "ansible_loop": _public_loop_metadata(entry.extended)}
        if getattr(entry, "extended", None) else entry for entry in entries
    ]}


def _with_high_vars(overlay, values):
    out = dict(overlay)
    out.update(values)
    high = dict(overlay.get(_HIGH_VARS_KEY) or {})
    high.update(values)
    out[_HIGH_VARS_KEY] = high
    return out


def _override_ctx(task, res, ctx, template=None):
    """Variables visible to changed_when/failed_when.

    TaskExecutor exposes the registered result and any facts the action
    returned, never the bare result keys (``rc``, ``stdout``...).
    """
    ectx = dict(ctx)
    facts = res.get("ansible_facts")
    action = (task.get("action") or "").rsplit(".", 1)[-1]
    clean_action = action in ("set_fact", "include_vars")
    modern_facts = _core_at_least(2, 21)
    delegate_facts = False
    if isinstance(facts, dict) and task.get("delegate_to") and (clean_action or modern_facts):
        flag = task.get("delegate_facts")
        delegate_facts = _to_bool(template(flag, ctx) if template else flag)
    if isinstance(facts, dict) and action != "debug" and not delegate_facts:
        config = ctx.get("__ansiroll_controller_config") or {}
        if clean_action:
            ectx.update(facts)
        elif config.get("INJECT_FACTS_AS_VARS", True):
            restricted = set(config.get("ansiroll_restricted_facts", ("inventory_hostname",)))
            prefixes = tuple(config.get("ansiroll_connection_fact_prefixes", ()))
            ectx.update({key: _without_internal_fact_keys(value) for key, value in facts.items()
                         if key.startswith("ansible_ssh_host_key_")
                         or (key not in restricted
                             and not key.startswith(("_ansible_", "ansible_become_"))
                             and not re.match(r"^ansible_.*_interpreter$", key)
                             and (not key.startswith(prefixes)
                                  or key.endswith(("_bridge", "_gwbridge"))))})
        if not clean_action or (modern_facts and res.get("_ansible_facts_cacheable")):
            existing = ctx.get("ansible_facts")
            namespaced = _normalized_facts(facts, preserve_local=True)
            if not modern_facts:
                namespaced = {"ansible_facts": namespaced}
            ectx["ansible_facts"] = _f_combine(
                existing if isinstance(existing, dict) else {}, namespaced,
                recursive=config.get("DEFAULT_HASH_BEHAVIOUR") == "merge")
    if task.get("register"):
        ectx[task["register"]] = _registered_result(task, res)
    return ectx


def _without_internal_fact_keys(value):
    if isinstance(value, dict):
        return {key: _without_internal_fact_keys(item) for key, item in value.items()
                if not (isinstance(key, str) and key.startswith("_ansible_"))}
    if isinstance(value, list):
        return [_without_internal_fact_keys(item) for item in value]
    return value


def _normalized_facts(facts, preserve_local=False):
    return {key[8:] if isinstance(key, str) and key.startswith("ansible_")
            and not (preserve_local and key == "ansible_local") else key: value
            for key, value in facts.items()}


def _strip_omit(args):
    if isinstance(args, dict):
        return {k: v for k, v in args.items() if v != _OMIT}
    return args


def _setup_omit(args):
    if not _core_at_least(2, 19):
        return _fail_on_undef(_strip_omit(args))
    if isinstance(args, dict):
        return {key: _setup_omit(value) for key, value in args.items() if value != _OMIT and value is not _KEYWORD_OMIT}
    if isinstance(args, (list, tuple)):
        return [_setup_omit(value) for value in args if value != _OMIT and value is not _KEYWORD_OMIT]
    return _fail_on_undef(args)


def _fail_on_undef(value, *, allow_missing=False):
    """Raise nested undefined errors, optionally allowing missing values."""
    if isinstance(value, dict):
        for k, v in value.items():
            _fail_on_undef(k, allow_missing=allow_missing)
            _fail_on_undef(v, allow_missing=allow_missing)
    elif isinstance(value, (list, tuple, _LazyMappingEntries)):
        for v in value:
            _fail_on_undef(v, allow_missing=allow_missing)
    elif _is_undef(value):
        if allow_missing:
            _raise_captured_template_error(value)
        else:
            value._fail_with_undefined_error()
    return value


def _debug_var_value(value):
    if not _core_at_least(2, 19):
        try:
            return _fail_on_undef(_mark_unsafe(value))
        except jinja2.UndefinedError:
            return "VARIABLE IS NOT DEFINED!"

    error_count = 0

    def replace(v):
        nonlocal error_count
        if _is_undef(v):
            try:
                v._fail_with_undefined_error()
            except jinja2.UndefinedError as ex:
                error_count += 1
                return "<< error %d - %s >>" % (error_count, ex)
        if isinstance(v, dict):
            return {k: replace(x) for k, x in v.items()}
        if isinstance(v, (list, tuple, _LazyMappingEntries)):
            return [replace(x) for x in v]
        return v

    return replace(value)


def _condition_contains_string(value, string_type):
    if isinstance(value, string_type):
        return True
    if isinstance(value, (_LazyTplDict, _LazyTplList, _LazyTplTuple)):
        # The condition renderer observes members it actually accesses,
        # after the current loop item has been bound.
        return False
    if isinstance(value, dict):
        return any(
            _condition_contains_string(item, string_type)
            for item in value.values()
        )
    if isinstance(value, (list, tuple)):
        return any(_condition_contains_string(item, string_type) for item in value)
    return False


class TaskFailed(Exception):
    """Raised when a task fails and is not ignored (drives block/rescue)."""

    def __init__(self, name, task=None, result=None, *, executed_args=None):
        super(TaskFailed, self).__init__(name)
        self.task = task or {"name": name}
        self.result = result or {"failed": True, "msg": str(name)}
        self.executed_args = executed_args
        self.pending_includes = None


class MissingHandler(Exception):
    """A changed task requested a handler that has not been loaded."""


class HostUnreachable(TaskFailed):
    counted = True
    ends_play = True


class VarsFilesError(Exception):
    """A vars_files failure, which aborts the whole run in Ansible; rc is ansible-playbook's exit code."""

    def __init__(self, message, rc=1):
        Exception.__init__(self, message)
        self.rc = rc


class ConditionalError(Exception):
    """Evaluating a `when` conditional failed (undefined variable, error)."""


class UntrustedConditional(ConditionalError):
    """A conditional contained an embedded template and was refused."""


class _BrokenConditional(RuntimeError):
    """A conditional violated ansible-core's expression or result requirements."""


def _conditional_error_message(cond, error, keyword="when"):
    """Ansible's message for a conditional that raised while being evaluated.
    `keyword` names the failing expression (`when`, `until`); None for
    assert, whose message carries no expression prefix."""
    if isinstance(cond, dict) and len(cond) == 1:
        cond = list(cond.values())[0]
    if keyword is None or not _core_at_least(2, 21):
        prefix = "Task failed: "
    else:
        prefix = "Task failed: %s '%s' expression failed: " % (
            "An" if keyword[0] in "aeiou" else "A", keyword)
    if isinstance(error, _BrokenConditional):
        return prefix + str(error)
    if _core_at_least(2, 19):
        kind = ("Error while evaluating conditional"
                if isinstance(error, jinja2.UndefinedError)
                else "Error rendering expression")
        return "%s%s: %s" % (prefix, kind, error)
    return ("The conditional check '%s' failed. The error was: error while "
            "evaluating conditional (%s): %s" % (cond, cond, error))


class _UnsupportedLookup(Exception):
    """No built-in implementation for this lookup plugin name."""


class _FileLookupOptionError(TypeError):
    """The file plugin rejected a strip option."""


def _ansible_boolean(value):
    """ansible.module_utils.parsing.convert_bool.boolean(value, strict=False)."""
    if isinstance(value, bool):
        return value
    normalized = value
    if isinstance(value, bytes):
        normalized = value.decode("utf-8", "surrogateescape")
    if isinstance(normalized, str):
        normalized = normalized.lower().strip()
    try:
        return normalized in ("y", "yes", "on", "1", "true", "t", 1, 1.0)
    except TypeError:
        return False


def _vault_source_recompile_note(task):
    options = task.get("_vault_source_inputs") or ("src",)
    return "Resolve %s at compile time." % ", ".join(options)


def _to_bool(value):
    if value is _KEYWORD_OMIT:
        return False
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in ("true", "yes", "on", "1")
    return bool(value)


_BOOLEANS_TRUE = frozenset(("y", "yes", "on", "1", "true", "t", 1))
_BOOLEANS_FALSE = frozenset(("n", "no", "off", "0", "false", "f", 0))


def _boolean(value, strict=False, *, reject_unhashable=False):
    """Keyword/action-arg coercion: ansible.module_utils.parsing.convert_bool
    .boolean, which (unlike the `bool` filter) also accepts y/t and n/f."""
    if isinstance(value, bool):
        return value
    if isinstance(value, (str, bytes)):
        if isinstance(value, bytes):
            value = value.decode("utf-8", "replace")
        value = value.lower().strip()
    try:
        if value in _BOOLEANS_TRUE:
            return True
        if not strict or value in _BOOLEANS_FALSE:
            return False
    except TypeError:
        if reject_unhashable:
            raise
        if not strict:
            return False
    raise TypeError("Invalid boolean value")


def _vars_hash_mapping(value):
    return isinstance(value, (dict, _RawSnapshotMapping)) and value.keys() not in (
        {"__ansiroll_unsafe__"}, {"__ansiroll_vault__"})


def _f_combine(d, *others, **kwargs):
    recursive = kwargs.get("recursive", False)

    # Copy through items(): dict(lazy_view) bypasses rendering on Python 3.5.
    def merge(a, b):
        out = dict(a.items())
        for k, v in b.items():
            if recursive and _vars_hash_mapping(out.get(k)) and _vars_hash_mapping(v):
                out[k] = merge(out[k], v)
            else:
                out[k] = v
        return out
    result = dict((d or {}).items())
    for o in others:
        result = merge(result, o or {})
    return result


def _f_dict2items(d, key_name="key", value_name="value"):
    return [{key_name: k, value_name: v} for k, v in (d or {}).items()]


def _f_items2dict(lst, key_name="key", value_name="value"):
    return {i[key_name]: i[value_name] for i in (lst or [])}


def _f_regex_replace(s="", pattern="", repl="", ignorecase=False,
                     multiline=False, count=0, mandatory_count=0):
    # Mirrors ansible.plugins.filter.core.regex_replace.
    import re
    flags = 0
    if ignorecase:
        flags |= re.I
    if multiline:
        flags |= re.M
    text = s if isinstance(s, str) else str(s)
    output, subs = re.compile(pattern, flags).subn(repl, text, count=count)
    if mandatory_count and mandatory_count != subs:
        raise ValueError("'%s' should match %d times, but matches %d times "
                         "in '%s'" % (pattern, mandatory_count, count, s))
    return output


def _f_regex_search(s, pattern, *args, **kwargs):
    import re
    m = re.search(pattern, str(s))
    if not m:
        return None
    if args:
        groups = [m.group(int(a[1:]) if str(a).startswith("\\") else a) for a in args]
        return groups
    return m.group(0)


def _f_regex_findall(s, pattern, multiline=False, ignorecase=False):
    import re
    flags = 0
    if multiline:
        flags |= re.M
    if ignorecase:
        flags |= re.I
    return re.findall(pattern, str(s), flags)


def _f_mandatory(v):
    if _is_undef(v):
        raise ValueError("Mandatory variable not defined.")
    return v


def _f_b64decode(v):
    import base64
    return base64.b64decode(_to_text_str(v)).decode("utf-8", "surrogateescape")


def _f_b64encode(v):
    import base64
    return base64.b64encode(_to_text_str(v).encode("utf-8", "surrogateescape")).decode("ascii")


def _to_text_str(v):
    return v if isinstance(v, str) else ("" if v is None else str(v))


def _f_ternary(condition, true_val, false_val=None, none_val=None):
    if condition is None and none_val is not None:
        return none_val
    # Ansible uses plain Python truthiness here, not boolean coercion.
    return true_val if condition else false_val


def _f_hash(v, hashtype="sha1"):
    import hashlib
    return hashlib.new(hashtype, _to_text_str(v).encode("utf-8", "surrogateescape")).hexdigest()


def _f_to_uuid(v, namespace="361E6D51-FAEC-444A-9079-341386DA8E2E"):
    import uuid
    return str(uuid.uuid5(uuid.UUID(namespace), _to_text_str(v)))


_STRPTIME_OFFSET_PATTERN = r"(?P<z>[+-]\d\d:?[0-5]\d(?::?[0-5]\d(?:\.\d{1,6})?)?|Z)"


def _f_to_datetime(string, format="%Y-%m-%d %H:%M:%S"):
    if (_is_undef(string) or _is_undef(format)) and _core_at_least(2, 19):
        return string if _is_undef(string) else format
    names = globals().get("_INJECTED_TIMEZONE_NAMES")
    zone = re.search(r"(?<!%)(?:%%)*%Z", format) if names else None
    if zone is not None:
        from _strptime import TimeRE

        time_re = TimeRE()
        time_re["Z"] = "(?P<Z>%s)" % "|".join(re.escape(name) for name in sorted(names, key=len, reverse=True))
        if sys.version_info < (3, 7):
            time_re["z"] = _STRPTIME_OFFSET_PATTERN
        match = time_re.compile(format).match(string)
        if match is None or match.end() != len(string):
            raise ValueError("time data %r does not match format %r" % (string, format))
        # UTC is accepted by every agent. %Z is informational unless the
        # format also contains a numeric offset, in which case it names it.
        start, end = match.span("Z")
        value = _strptime_on_agent(string[:start] + "UTC" + string[end:], format)
        if value.tzinfo is not None:
            value = value.replace(tzinfo=_dt.timezone(value.utcoffset(), match.group("Z")))
        return value
    return _strptime_on_agent(string, format)


def _strptime_on_agent(string, format):
    # Python < 3.7 recognizes only a compact numeric offset for %z.
    if sys.version_info < (3, 7):
        directive = re.search(r"(?<!%)(?:%%)*%z", format)
        if directive is not None:
            result = _strptime_with_legacy_offset(string, format, directive)
            if result is not None:
                return result
            raise ValueError("time data %r does not match format %r" % (string, format))
    return _dt.datetime.strptime(string, format)


def _strptime_with_legacy_offset(string, format, directive):
    from _strptime import TimeRE

    # Match the complete format with modern %z width before validating the
    # selected spelling. Locale-sensitive directives use the local parser.
    time_re = TimeRE()
    time_re["z"] = _STRPTIME_OFFSET_PATTERN
    match = time_re.compile(format).match(string)
    if match is None or match.end() != len(string):
        return None
    token = match.group("z")
    if token == "z":
        return None
    if token == "Z":
        compact, seconds, micros = "+0000", 0, 0
    else:
        offset_fields, _, fraction = token.partition(".")
        colon = offset_fields[3] == ":"
        digits = offset_fields.replace(":", "")
        if len(digits) == 7 and (colon and len(offset_fields) != 9 or not colon and ":" in offset_fields):
            return None
        compact = digits[:5]
        seconds = int(digits[5:] or "0")
        micros = int(fraction.ljust(6, "0"))

    marker = "\0"
    while marker in string or marker in format:
        marker += "\0"
    pattern = format[:directive.end() - 2] + marker + format[directive.end():] + " %z"
    start, end = match.span("z")
    value = _dt.datetime.strptime(string[:start] + marker + string[end:] + " " + compact, pattern)
    if seconds or micros:
        raise ValueError("Python before 3.7 cannot represent a UTC offset with seconds or fractions")
    return value


def _initialize_time_locale(name=""):
    if not _core_at_least(2, 14):
        return
    import locale

    try:
        locale.setlocale(locale.LC_TIME, name)
    except locale.Error:
        # The target may not have the locale installed.
        pass


def _f_unique(seq):
    out = []
    for x in seq or []:
        if x not in out:
            out.append(x)
    return out


def _f_flatten(seq, levels=None):
    out = []
    for x in seq or []:
        if isinstance(x, (list, tuple, _LazyMappingEntries, _RawSnapshotList)):
            if levels is None or levels > 0:
                out.extend(_f_flatten(x, None if levels is None else levels - 1))
            else:
                out.append(x)
        else:
            out.append(x)
    return out


def _yaml_module():
    """Load Ansiroll's private, pure-Python YAML implementation.

    Generated agents get it from the in-memory import bundle (and are exec'd
    without ``__file__``).  Importing the source package directly puts the
    shipped ZIP first on sys.path so no other ``ansiroll_yaml`` can shadow it.
    """
    here = globals().get("__file__")
    if here:
        bundle = os.path.join(os.path.dirname(here), "vendor", "pyyaml-py35.zip")
        if os.path.isfile(bundle) and bundle not in sys.path:
            sys.path.insert(0, bundle)
    import ansiroll_yaml
    return ansiroll_yaml


def _yaml_plain_key(k, memo):
    """Convert a mapping key.  Keys are hashable, so a key tuple holds no
    mutable container and cannot be part of a cycle; keep it a tuple."""
    if isinstance(k, str):
        return "".join([k]) if type(k) is not str else k
    if not isinstance(k, tuple):
        return k
    if id(k) not in memo:
        memo[id(k)] = (k, tuple(_yaml_plain_key(x, memo) for x in k))
    return memo[id(k)][1]


def _yaml_plain(v, memo=None, key_memo=None):
    """Materialize runtime wrappers (lazy vars, trusted strings) into the
    built-in types supported by the serializers.

    Shared and self-referencing containers keep their identity: each output
    container is registered before its children are converted, so PyYAML can
    still emit aliases.  Tuple values become lists (SafeDumper writes both as
    sequences) so they can be registered up front too.
    """
    if memo is None:
        memo, key_memo = {}, {}
    if isinstance(v, str):
        return "".join([v]) if type(v) is not str else v
    if not isinstance(v, (dict, list, tuple, _LazyMappingEntries, _RawSnapshotMapping, _RawSnapshotList)):
        return v
    # Lazy wrappers are rebuilt on every access; key them by the raw
    # container they wrap so recursion through them is still detected, plus
    # the context they were created under (one raw container can render
    # differently in two contexts).  ``_origin`` stays stable across accesses,
    # unlike the fresh context dict a dynamic wrapper builds each time.
    origin = getattr(v, "_origin", None)
    key = (id(getattr(v, "_raw", v)), id(origin) if origin is not None else None)
    if key in memo:
        return memo[key][1]
    if isinstance(v, (dict, _RawSnapshotMapping)):
        out = {}
        memo[key] = (v, out)
        for k, x in v.items():
            out[_yaml_plain_key(k, key_memo)] = _yaml_plain(x, memo, key_memo)
        return out
    out = []
    memo[key] = (v, out)
    out.extend(_yaml_plain(x, memo, key_memo) for x in v)
    return out


def _f_to_yaml(v, **kwargs):
    options = dict(kwargs)
    options.setdefault("default_flow_style", False)
    return _yaml_module().safe_dump(_yaml_plain(v), **options)


def _f_from_yaml(v):
    return _yaml_module().safe_load(v)


def _f_union(a, b):
    out = list(a or [])
    for x in (b or []):
        if x not in out:
            out.append(x)
    return _f_unique(out)


def _f_intersect(a, b):
    b = b or []
    return _f_unique([x for x in (a or []) if x in b])


def _f_difference(a, b):
    b = b or []
    return _f_unique([x for x in (a or []) if x not in b])


def _f_symmetric_difference(a, b):
    a = a or []
    b = b or []
    return _f_unique([x for x in a if x not in b] + [x for x in b if x not in a])


def _f_quote(v):
    try:
        import shlex
        return shlex.quote(_to_text_str(v))
    except Exception:
        return _to_text_str(v)


def _f_comment(text, style="plain", **kwargs):
    beginning, decoration, end = {
        "plain": ("", "# ", ""),
        "erlang": ("", "% ", ""),
        "c": ("", "// ", ""),
        "cblock": ("/*", " * ", " */"),
        "xml": ("<!--", " - ", "-->"),
    }[style]
    decoration = kwargs.get("decoration", decoration)
    border = decoration.rstrip()
    newline = kwargs.get("newline", "\n")
    beginning = kwargs.get("beginning", beginning)
    end = kwargs.get("end", end)
    prefix = kwargs.get("prefix", border)
    postfix = kwargs.get("postfix", border)
    content = (decoration + text.replace(newline, newline + decoration)).replace(
        decoration + newline, border + newline)
    if prefix:
        line = newline if prefix == newline else prefix + newline
        content = line * int(kwargs.get("prefix_count", 1)) + content
    content += newline.join([""] + [postfix] * kwargs.get("postfix_count", 1))
    if beginning:
        content = beginning + newline + content
    if end:
        content += newline + end
    return content


def _f_to_json(v, **kwargs):
    return json.dumps(_mark_unsafe(v, reject_vault=True), **kwargs)


def _view_json_options(options):
    """Expand the runtime's mapping and sequence views when encoding JSON."""
    options = dict(options)

    def expand(value, fallback):
        if isinstance(value, (_LazyMappingEntries, _RawSnapshotList)):
            return list(value)
        if isinstance(value, _RawSnapshotMapping):
            return dict(value)
        return fallback(value)

    fallback = options.get("default")
    if fallback is not None:
        options["default"] = lambda value: expand(value, fallback)
    else:
        encoder = options.get("cls") or json.JSONEncoder

        class ViewEncoder(encoder):
            def default(self, value):
                return expand(value, super().default)

        options["cls"] = ViewEncoder
    return options


def _jinja_tojson(eval_ctx, value, indent=None):
    policies = eval_ctx.environment.policies
    options = _view_json_options(policies["json.dumps_kwargs"])
    if indent is not None:
        options["indent"] = indent
    return jinja2.utils.htmlsafe_json_dumps(value, policies["json.dumps_function"], **options)


def _f_unvault(v, secret):
    """Decrypt an Ansible Vault AES256 scalar using its supplied secret."""
    if not (isinstance(v, dict) and set(v.keys()) == {"__ansiroll_vault__"}):
        return v
    import hashlib
    import hmac
    text = v["__ansiroll_vault__"]
    lines = text.strip().splitlines()
    if not lines or not lines[0].startswith("$ANSIBLE_VAULT;1.1;AES256"):
        raise ValueError("Unsupported vault format")
    try:
        payload = bytes.fromhex("".join(lines[1:]))
        salt_hex, digest_hex, ciphertext_hex = payload.split(b"\n", 2)
        salt = bytes.fromhex(salt_hex.decode("ascii"))
        expected_digest = bytes.fromhex(digest_hex.decode("ascii"))
        ciphertext = bytes.fromhex(ciphertext_hex.decode("ascii"))
        derived = hashlib.pbkdf2_hmac(
            "sha256", str(secret).encode("utf-8"), salt, 10000, dklen=80)
        key, hmac_key, iv = derived[:32], derived[32:64], derived[64:80]
        actual_digest = hmac.new(hmac_key, ciphertext, hashlib.sha256).digest()
        if not hmac.compare_digest(actual_digest, expected_digest):
            raise ValueError("HMAC verification failed")
        try:
            from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
            decryptor = Cipher(algorithms.AES(key), modes.CTR(iv)).decryptor()
            plaintext = decryptor.update(ciphertext) + decryptor.finalize()
        except ImportError:
            proc = subprocess.run(
                ["openssl", "enc", "-aes-256-ctr", "-d", "-K", key.hex(),
                 "-iv", iv.hex(), "-nopad"], input=ciphertext,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            if proc.returncode:
                raise ValueError(proc.stderr.decode("utf-8", "replace").strip())
            plaintext = proc.stdout
        pad = plaintext[-1]
        if not 1 <= pad <= 16 or plaintext[-pad:] != bytes([pad]) * pad:
            raise ValueError("Invalid vault padding")
        return _UnsafeTemplate(plaintext[:-pad].decode("utf-8"))
    except (ValueError, IndexError) as e:
        raise ValueError("Unable to decrypt vault value: %s" % e)


# A growing subset of Ansible's Jinja2 filters (v1 fidelity best-effort, pure stdlib).
_ANSIBLE_FILTERS = {
    "bool": _to_bool,
    "to_json": _f_to_json,
    "to_nice_json": lambda v, **k: _f_to_json(v, indent=4, sort_keys=True, **k),
    "from_json": lambda v: json.loads(v),
    "to_yaml": _f_to_yaml,
    "to_nice_yaml": _f_to_yaml,
    "from_yaml": _f_from_yaml,
    "unvault": _f_unvault,
    "combine": _f_combine,
    "dict2items": _f_dict2items,
    "items2dict": _f_items2dict,
    "regex_replace": _f_regex_replace,
    "regex_search": _f_regex_search,
    "regex_findall": _f_regex_findall,
    "regex_escape": lambda v, **k: __import__("re").escape(_to_text_str(v)),
    "mandatory": _f_mandatory,
    "b64decode": _f_b64decode,
    "b64encode": _f_b64encode,
    "ternary": _f_ternary,
    "hash": _f_hash,
    "checksum": lambda v: _f_hash(v, "sha1"),
    "to_uuid": _f_to_uuid,
    "to_datetime": _f_to_datetime,
    "ansible.builtin.to_datetime": _f_to_datetime,
    "unique": _f_unique,
    "union": _f_union,
    "intersect": _f_intersect,
    "difference": _f_difference,
    "symmetric_difference": _f_symmetric_difference,
    "flatten": _f_flatten,
    "quote": _f_quote,
    "comment": _f_comment,
    "ansible.builtin.comment": _f_comment,
    "type_debug": lambda v: _type_debug(v),
    "basename": lambda v: os.path.basename(str(v)),
    "dirname": lambda v: os.path.dirname(str(v)),
    "expanduser": lambda v: os.path.expanduser(str(v)),
    "realpath": lambda v: os.path.realpath(str(v)),
    "splitext": lambda v: list(os.path.splitext(str(v))),
    "split": lambda v, separator=None, maxsplit=-1: str(v).split(separator, maxsplit),
    "default": lambda v, d="", b=False: (d if ((b and not v) or _is_undef(v)) else v),
}


def _vkey(s):
    import re
    key = []
    for p in re.split(r"[.\-_+~]", str(s)):
        key.append((1, int(p)) if p.isdigit() else (0, p))
    return key


def _test_version(value, version, operator="eq", strict=None, version_type=None):
    import operator as _op
    ops = {"==": _op.eq, "=": _op.eq, "eq": _op.eq, "!=": _op.ne, "ne": _op.ne,
           ">": _op.gt, "gt": _op.gt, ">=": _op.ge, "ge": _op.ge,
           "<": _op.lt, "lt": _op.lt, "<=": _op.le, "le": _op.le}
    fn = ops.get(str(operator))
    if fn is None:
        return False
    try:
        from packaging.version import Version
        return fn(Version(str(value)), Version(str(version)))
    except Exception:
        return fn(_vkey(value), _vkey(version))


def _test_match(value, pattern):
    import re
    return re.match(pattern, str(value)) is not None


def _test_search(value, pattern):
    import re
    return re.search(pattern, str(value)) is not None


def _as_result(v):
    return v if isinstance(v, dict) else {}


def _test_succeeded(result):
    return not _as_result(result).get("failed", False)


# A subset of Ansible's Jinja2 tests (pure stdlib).
_ANSIBLE_TESTS = {
    "version": _test_version,
    "version_compare": _test_version,
    "match": _test_match,
    "search": _test_search,
    "regex": lambda v, pattern, **k: _test_search(v, pattern),
    "succeeded": _test_succeeded,
    "success": _test_succeeded,
    "successful": _test_succeeded,
    "failed": lambda r: _as_result(r).get("failed", False),
    "failure": lambda r: _as_result(r).get("failed", False),
    "changed": lambda r: _as_result(r).get("changed", False),
    "change": lambda r: _as_result(r).get("changed", False),
    "skipped": lambda r: _as_result(r).get("skipped", False),
    "skip": lambda r: _as_result(r).get("skipped", False),
    "contains": lambda seq, value: value in seq,
    "truthy": lambda v, convert_bool=False: _to_bool(v) if convert_bool else bool(v),
    "falsy": lambda v, convert_bool=False: (not _to_bool(v)) if convert_bool else (not bool(v)),
    "ansible._protomatter.tagged_with": (
        lambda value, tag: (
            str(tag) == "TrustedAsTemplate"
            and isinstance(value, _TrustedAsTemplateValue)
        )
    ),
}


def _setup_builtin_lookup(name):
    namespace, _, short = name.rpartition(".")
    if namespace in ("", "ansible.builtin", "ansible.legacy") and short in ("env", "config", "file"):
        return short
    return None


class _SetupLookupError(ValueError):
    """A setup lookup error that must abort even if its result is unused."""


class _SetupFileLookupError(_SetupLookupError):
    """A file read failure whose enclosing lookup may handle it."""


class _SetupLookupUndefined(_SetupLookupError, jinja2.UndefinedError):
    """An eager lookup failure handled by the enclosing setup template."""


def _legacy_setup_supports_lookup(name):
    namespace, _, short = name.rpartition(".")
    local = short in ("vars", "list", "items", "flattened", "together", "dict", "nested", "indexed_items")
    return _setup_builtin_lookup(name) is not None or (namespace in ("", "ansible.builtin", "ansible.legacy") and local)


def _warn_setup_template(ctx, message, *, key=None):
    warnings = ctx.get(_LEGACY_SETUP_TEMPLATE)
    if warnings is not None:
        key = message if key is None else key
        if key in warnings:
            return
        warnings.add(key)
    sys.stderr.write("[WARNING]: %s\n" % message)


def _setup_lookup_error_mode(value):
    return value if isinstance(value, str) and value in ("ignore", "warn") else "strict"


def _recover_legacy_lookup_error(ctx, name, kwargs, error, *, strict_error=_SetupLookupError):
    if _LEGACY_SETUP_TEMPLATE not in ctx:
        return False
    if isinstance(error, (jinja2.UndefinedError, _SetupLookupError)):
        return False
    mode = _setup_lookup_error_mode(kwargs.get("errors"))
    message = "lookup plugin %r failed: %s" % (name, error)
    if mode == "warn":
        _warn_setup_template(ctx, message)
    elif mode != "ignore":
        raise strict_error(message) from error
    return True


def _setup_lookup_error(ctx, name, kwargs, message, *, option_error=False):
    if _core_at_least(2, 19):
        mode = kwargs.get("errors")
        if mode == "warn":
            _warn_setup_template(ctx, "lookup plugin %r failed: %s" % (name, message))
            return None
        if mode == "ignore":
            return None
        return _SetupLookupMarker(message)
    elif not option_error and _recover_legacy_lookup_error(ctx, name, kwargs, ValueError(message)):
        return None
    raise _SetupLookupError(message)


def _setup_config_scope_option(value):
    if value is None or isinstance(value, str):
        return value
    if isinstance(value, (bool, int, float, complex)):
        return str(value)
    raise ValueError("Invalid type provided for config scope: %r" % (value,))


def _lookup_values(name, args, kwargs, ctx=None):
    ctx = ctx or {}
    qualified_name = str(name)
    name = qualified_name.rsplit(".", 1)[-1]
    if name in ("file", "pipe") and ctx.get("__ansiroll_vars_file_selector"):
        raise ValueError("lookup %r in a vars_files selector requires recompilation on the controller" % name)
    setup_lookups = ctx.get("__ansiroll_setup_controller_lookups")
    if _LEGACY_SETUP_TEMPLATE in ctx:
        if not _legacy_setup_supports_lookup(qualified_name):
            raise _SetupLookupError("setup requires an uncaptured controller lookup %r" % qualified_name)
        setup_lookups = setup_lookups or {}
    if setup_lookups is not None and name in ("env", "config", "file") and not _setup_builtin_lookup(qualified_name):
        raise _UnsupportedLookup(qualified_name)
    plugin_config = False
    if setup_lookups is not None and name == "config" and _core_at_least(2, 12):
        try:
            plugin_type, plugin_name = (_setup_config_scope_option(kwargs.get(key))
                                        for key in ("plugin_type", "plugin_name"))
        except ValueError as error:
            return _setup_lookup_error(ctx, qualified_name, kwargs, str(error), option_error=True)
        plugin_config = bool(plugin_type or plugin_name)
    if setup_lookups is not None and name in ("env", "config") and "default" not in kwargs and not plugin_config:
        known = setup_lookups.get(name, ())
        if any(str(term) not in known for term in args):
            raise ValueError("setup requires an uncaptured controller %s value; pass the option's input through "
                             "extra vars or select the vars file at compile time" % name)
    if name == "vars":
        legacy_setup = _LEGACY_SETUP_TEMPLATE in ctx
        has_default = "default" in kwargs and (not legacy_setup or kwargs["default"] is not None)
        vals = []
        for a in args:
            key = str(a)
            if ctx is not None and key in ctx:
                value = ctx[key]
                _raise_captured_template_error(value)
                if not _is_undef(value):
                    vals.append(value)
                    continue
            if has_default:
                vals.append(kwargs["default"])
            else:
                message = "lookup vars: no variable named %r" % key
                if legacy_setup:
                    raise _SetupLookupUndefined(message)
                raise jinja2.UndefinedError(message)
        return vals
    if name == "env":
        default = kwargs.get("default", "")
        controller_env = ctx.get("__ansiroll_controller_env")
        if setup_lookups is not None:
            controller_env = {**(controller_env or {}), **setup_lookups.get("env_values", {})}
        if (_LEGACY_SETUP_TEMPLATE in ctx and _core_at_least(2, 13) and _is_undef(default)
                and any(str(term) not in controller_env for term in args)):
            raise _SetupLookupUndefined(default._undefined_message)
        if isinstance(controller_env, dict):
            return [controller_env.get(str(a), default) for a in args]
        return [os.environ.get(str(a), default) for a in args]
    if name == "config":
        controller_config = ctx.get(
            "__ansiroll_controller_config"
        )
        if setup_lookups is not None:
            controller_config = {**(controller_config or {}), **setup_lookups.get("config_values", {})}
        if plugin_config and setup_lookups is not None:
            if not (isinstance(plugin_type, str) and plugin_type and isinstance(plugin_name, str) and plugin_name):
                return _setup_lookup_error(ctx, qualified_name, kwargs,
                                           "Both plugin_type and plugin_name are required, cannot use one without the other",
                                           option_error=True)
            plugin_options = setup_lookups.get("plugin_config", {}).get(plugin_type, {}).get(plugin_name, {})
            if any(str(term) not in plugin_options for term in args):
                message = "setup requires an uncaptured controller config option for %s plugin %r" % (
                    plugin_type, plugin_name)
                if _core_at_least(2, 19):
                    return _SetupLookupMarker(message)
                raise _SetupLookupError(message)
            controller_config = {term: pair for term, pair in plugin_options.items() if pair is not None}
        if _LEGACY_SETUP_TEMPLATE in ctx or (plugin_config and setup_lookups is not None):
            mode = kwargs.get("on_missing", "error")
            raw_mode = not _core_at_least(2, 12)
            if raw_mode and isinstance(mode, str):
                mode = mode.lower()
            elif not raw_mode and mode is None:
                mode = "error"
            if not isinstance(mode, str) or mode not in ("error", "warn", "skip"):
                return _setup_lookup_error(ctx, qualified_name, kwargs,
                                           '"on_missing" must be one of "error", "warn" or "skip"',
                                           option_error=not raw_mode)
            show_origin = _core_at_least(2, 16) and _ansible_boolean(kwargs.get("show_origin", False))
            values = []
            for term in map(str, args):
                if term in controller_config:
                    entry = controller_config[term]
                    if plugin_config and isinstance(entry, dict):
                        option_error = "options_error" in entry
                        return _setup_lookup_error(ctx, qualified_name, kwargs,
                                                   entry["options_error" if option_error else "error"],
                                                   option_error=option_error)
                    if plugin_config:
                        value = list(entry) if _core_at_least(2, 19) else tuple(entry)
                    else:
                        value = (entry, None)
                    values.append(value if show_origin else value[0])
                elif mode == "warn":
                    _warn_setup_template(ctx, "Skipping, did not find setting %s" % term)
                elif mode == "error":
                    return _setup_lookup_error(ctx, qualified_name, kwargs, "Unable to find setting %s" % term)
            return values
        if isinstance(controller_config, dict):
            return [controller_config.get(str(a)) for a in args]
        return [None for _a in args]
    if name == "file":
        # Core 2.14+ falls back to the option default for explicit null.
        if kwargs.get("rstrip", True) is None and _core_at_least(2, 14):
            kwargs = dict(kwargs, rstrip=True)
        vals = []
        lstrip = kwargs.get("lstrip", False)
        rstrip = kwargs.get("rstrip", True)
        # Core 2.12 began treating these as typed lookup options.
        if _core_at_least(2, 12):
            # Core 2.19's non-strict conversion accepts unhashable values.
            reject_unhashable = not _core_at_least(2, 19)
            try:
                lstrip = _boolean(lstrip, reject_unhashable=reject_unhashable)
                rstrip = _boolean(rstrip, reject_unhashable=reject_unhashable)
            except TypeError as error:
                raise _FileLookupOptionError(str(error)) from error
        if setup_lookups is not None:
            files = setup_lookups.get("file", {}).get(qualified_name, {})
            failures = setup_lookups.get("file_errors", {}).get(qualified_name, {})
            error_mode = kwargs.get("errors")
            if _LEGACY_SETUP_TEMPLATE in ctx and _is_undef(error_mode):
                raise _SetupLookupUndefined(error_mode._undefined_message)
            mode = _setup_lookup_error_mode(error_mode)
            for term in map(str, args):
                if term in failures:
                    message = "lookup plugin %r failed for controller file %r: %s" % (
                        qualified_name, term, failures[term])
                    if mode == "warn":
                        _warn_setup_template(ctx, message, key=(term, failures[term]))
                    elif mode != "ignore":
                        if _legacy_templating():
                            raise _SetupFileLookupError(message)
                        return _SetupLookupMarker(message)
                    return None
                if term not in files:
                    message = "setup requires an uncaptured controller file %r" % term
                    # A missing snapshot cannot establish whether the
                    # controller read would fail. Report it if used.
                    return _SetupLookupMarker(message)
                value = files[term]
                if lstrip:
                    value = value.lstrip()
                vals.append(value.rstrip() if rstrip else value)
            return vals
        dirs = ctx.get("__ansiroll_search_dirs") or []
        for a in args:
            path = os.path.expanduser(str(a))
            if not os.path.isabs(path):
                for d in dirs:
                    cand = os.path.join(d, path)
                    if os.path.exists(cand):
                        path = cand
                        break
            with open(path, encoding="utf-8", errors="surrogateescape", newline="") as f:
                text = f.read()
            if lstrip:
                text = text.lstrip()
            if rstrip:
                text = text.rstrip()
            vals.append(text)
        return vals
    if name == "pipe":
        vals = []
        for a in args:
            proc = subprocess.run(str(a), shell=True, stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE, universal_newlines=True)
            if proc.returncode != 0:
                raise RuntimeError("lookup plugin 'pipe' failed: command %r returned "
                                   "rc=%d: %s" % (a, proc.returncode, proc.stderr.strip()))
            vals.append(proc.stdout.rstrip("\n"))
        return vals
    try:
        return _loop_lookup(name, list(args))
    except _UnsupportedLookup:
        raise
    except Exception as error:
        if _recover_legacy_lookup_error(ctx, qualified_name, kwargs, error):
            return None
        raise


def _flatten_deep(terms):
    out = []
    for t in terms:
        if isinstance(t, (list, tuple, _RawSnapshotList)):
            out.extend(_flatten_deep(list(t)))
        elif t is not None:
            out.append(t)
    return out


def _loop_lookup(name, terms):
    """Shared semantics for the loop-shaped lookup plugins."""
    if name == "list":
        return list(terms)
    if name == "items":
        out = []
        for t in terms:
            if isinstance(t, (list, _RawSnapshotList)):
                out.extend(t)
            else:
                out.append(t)
        return out
    if name == "flattened":
        return _flatten_deep(terms)
    if name == "together":
        import itertools
        return [list(x) for x in itertools.zip_longest(*terms, fillvalue=None)]
    if name == "dict":
        if len(terms) == 1 and isinstance(terms[0], (dict, _RawSnapshotMapping)):
            return [{"key": k, "value": v} for k, v in terms[0].items()]
        raise RuntimeError("with_dict/dict lookup plugin expects a dictionary")
    if name == "nested":
        import itertools
        lists = [t if isinstance(t, (list, _RawSnapshotList)) else [t] for t in terms]
        return [list(x) for x in itertools.product(*lists)]
    if name == "indexed_items":
        out = []
        for t in terms:
            items = t if isinstance(t, (list, _RawSnapshotList)) else [t]
            out.extend(items)
        return [[i, item] for i, item in enumerate(out)]
    raise _UnsupportedLookup(name)


def _jinja_now(utc=False, fmt=None):
    dt = _dt.datetime.utcnow() if utc else _dt.datetime.now()
    return dt.strftime(fmt) if fmt else dt


def _legacy_setup_plain_lookup(ctx, kwargs):
    if ctx is None or _LEGACY_SETUP_TEMPLATE not in ctx:
        return False
    config = ctx.get("__ansiroll_controller_config") or {}
    return kwargs.get("allow_unsafe", config.get("DEFAULT_ALLOW_UNSAFE_LOOKUPS")) is True


def _lookup_result(vals, ctx, kwargs, wantlist=False):
    if _is_undef(vals):
        return vals
    if vals is None:
        return [] if wantlist else None
    if wantlist or _legacy_setup_plain_lookup(ctx, kwargs):
        return vals
    if len(vals) == 1:
        return vals[0]
    if ctx is not None and _LEGACY_SETUP_TEMPLATE in ctx:
        return ",".join(vals) if vals and all(isinstance(value, str) for value in vals) else vals
    return ",".join(str(value) for value in vals)


def _lookup(name, *args, **kwargs):
    # Ansible's lookup(): single value as-is, several joined with commas
    # (unless wantlist=True).
    ctx = kwargs.pop("_ansiroll_ctx", None)
    wantlist = kwargs.pop("wantlist", False)
    return _lookup_result(_lookup_values(name, args, kwargs, ctx), ctx, kwargs, wantlist)


def _query(name, *args, **kwargs):
    ctx = kwargs.pop("_ansiroll_ctx", None)
    kwargs.pop("wantlist", None)
    vals = _lookup_values(name, args, kwargs, ctx)
    return [] if vals is None else vals


def _lazy_container(value, rt, ctx, dynamic=False, origin=None, task_vars=False, *, delegated=False):
    if isinstance(value, dict):
        return _LazyTplDict(value, rt, ctx, dynamic, origin, task_vars, delegated=delegated)
    if isinstance(value, list):
        return _LazyTplList(value, rt, ctx, dynamic, origin, task_vars, delegated=delegated)
    return value


def _lazy_wrap(value, rt, ctx, dynamic=False, origin=None, task_vars=False, *, cache_block_members=False):
    if isinstance(value, _DelegatedTemplateValue):
        return value.resolve()
    if isinstance(value, _StandaloneHostVarsBinding):
        return value.resolve(rt, ctx, strict=rt._strict_var_resolution)
    if isinstance(value, _StandaloneHostFactBinding):
        return _LazyTplDict(value.resolve(rt, ctx), rt, ctx, dynamic, origin, task_vars)
    if isinstance(value, _TaskHostVars) and isinstance(ctx, _PlayVarScope):
        return _TaskHostVarView(value, ctx)
    if isinstance(value, (_LazyTplDict, _LazyTplList)) and value._lookup_member:
        return value
    if isinstance(value, (_LazyTplDict, _LazyTplList)) and value._dynamic:
        # Dynamic containers resolve their members in the task's context.
        return _lazy_wrap(value._raw, rt, ctx, task_vars=value._task_vars,
                          cache_block_members=_is_deferred_block_var(value) and _core_at_least(2, 19))
    if isinstance(value, _UntrustedConditionValue):
        return rt.templater._observe_untrusted(value)
    if task_vars and type(value) is str and _looks_templated(value):
        value = _TaskVarTemplate(value)
    if type(value) is tuple and rt.templater._untrusted_task_interpolation is not None:
        return _LazyTplTuple(value, rt, ctx)
    if isinstance(value, str) and ctx.get("__ansiroll_lazy_selector_members"):
        return rt.templater.render_string(value, ctx, strict=rt._strict_var_resolution)
    if isinstance(value, (str, tuple)):
        if getattr(rt, "_strict_var_resolution", False):
            return rt.template(value, ctx, strict=True)
        return rt.template(value, ctx)
    if isinstance(value, dict) and set(value.keys()) == {"__ansiroll_unsafe__"}:
        return rt.templater._observe_untrusted(_UntrustedConditionValue(value["__ansiroll_unsafe__"]))
    if isinstance(value, dict) and set(value.keys()) == {"__ansiroll_vault__"}:
        return value
    if task_vars and isinstance(ctx, _PlayVarScope) and isinstance(value, (dict, list)):
        key = id(value)
        if key not in ctx.task_containers:
            container = _lazy_container(value, rt, ctx, dynamic, origin, task_vars)
            if cache_block_members:
                container = _container_snapshot(container, inventory=False)
                container._cache_block_members = True
            ctx.task_containers[key] = container
        return ctx.task_containers[key]
    return _lazy_container(value, rt, ctx, dynamic, origin, task_vars)


def _observe_container_value(value, rt, render_ctx):
    if isinstance(value, _DelegatedTemplateValue):
        return value.resolve()
    templater = rt.templater
    if templater._untrusted_task_interpolation is not None and type(value) in (dict, list, tuple):
        return _lazy_wrap(value, rt, render_ctx())
    return templater._observe_untrusted(value)


def _read_lazy_member(container, value):
    if container._lookup_member:
        if isinstance(value, _DelegatedTemplateValue):
            value = value.resolve()
        return container._rt.templater._observe_untrusted(value)
    ctx = container._render_ctx()
    binding = getattr(container, "_task_binding", None)
    if binding is not None:
        ctx.active_task_bindings.append(binding)
    try:
        resolved = _lazy_wrap(value, container._rt, ctx, container._dynamic,
                              container._origin, container._task_vars,
                              cache_block_members=getattr(container, "_cache_block_members", False))
    finally:
        if binding is not None:
            ctx.active_task_bindings.pop()
    if binding is not None and isinstance(resolved, (_LazyTplDict, _LazyTplList)):
        resolved._task_binding = binding
    if isinstance(resolved, _Omit):
        templater = getattr(container._rt, "templater", None)
        if templater is not None:
            return _keyword_omit_value(resolved, templater._current_ctx)
    return resolved


class _LazyTplDict(dict):
    """A vars container whose values render only when accessed."""

    _lookup_member = False

    def __init__(self, raw, rt, ctx, dynamic=False, origin=None, task_vars=False, *, delegated=False):
        dict.__init__(self, raw)
        self._raw = raw
        self._rt = rt
        self._ctx = ctx
        # The context this view tree was created under; children share it.
        self._origin = ctx if origin is None else origin
        self._dynamic = dynamic
        self._task_vars = task_vars
        self._written_keys = set()
        self._check_materialized_members = delegated and _core_at_least(2, 19)

    def _render_ctx(self):
        if not self._dynamic:
            return self._ctx
        ctx = dict(self._ctx)
        ctx.update(self._rt.vars)
        self._rt._pin_magic_vars(ctx)
        return ctx

    def __getitem__(self, k):
        return self._resolve(k, dict.__getitem__(self, k))

    def _resolve(self, key, value):
        return self._read_member(value)

    def _read_member(self, value):
        return _read_lazy_member(self, value)

    def get(self, k, default=None):
        try:
            return self[k]
        except KeyError:
            return default

    def pop(self, key, *default):
        if len(default) > 1 or key not in self:
            return dict.pop(self, key, *default)
        original = dict.__getitem__(self, key)
        value = self._mutation_value(key, original)
        if key in self and dict.__getitem__(self, key) is original:
            del self[key]
        return value

    def popitem(self):
        if not self:
            return dict.popitem(self)
        keys = dict.keys(self)
        key = next(reversed(keys)) if sys.version_info >= (3, 8) else tuple(keys)[-1]
        return self._rt.templater._observe_untrusted(key), self.pop(key)

    def __delitem__(self, key):
        dict.__delitem__(self, key)
        self._written_keys.discard(key)

    def clear(self):
        dict.clear(self)
        self._written_keys.clear()

    def __setitem__(self, key, value):
        dict.__setitem__(self, key, value)
        self._written_keys.add(key)

    def update(self, *args, **kwargs):
        writes = dict(*args, **kwargs)
        dict.update(self, writes)
        self._written_keys.update(writes)

    def __ior__(self, other):
        self.update(other)
        return self

    def setdefault(self, key, default=None):
        if key in self:
            return self._mutation_value(key, dict.__getitem__(self, key))
        self[key] = default
        return default

    def _mutation_value(self, key, value):
        if key not in self._written_keys:
            return self._read_member(value)
        return _observe_container_value(value, self._rt, self._render_ctx)

    def keys(self):
        if self._rt.templater._untrusted_task_interpolation is None:
            return dict.keys(self)
        return KeysView(self)

    def items(self):
        return self._entries(include_keys=True)

    def values(self):
        return self._entries(include_keys=False)

    def _entries(self, *, include_keys):
        if (not isinstance(self, _HostVarView)
                and (self._check_materialized_members or self._rt.templater._resolving_delegated_file_value)):
            keys = self if include_keys else dict.keys(self)
            return self._delegated_entries(keys, include_keys=include_keys)
        entries = _LazyMappingEntries(self, include_keys=include_keys)
        converted = self._rt.templater._custom_plugin_args
        return _custom_plugin_arg(entries, converted) if converted is not None else entries

    def _delegated_entries(self, keys, *, include_keys):
        entries = []
        for key in keys:
            value = self[key]
            if _is_undef(value):
                # Keep the failure at the call result so default can recover.
                return value
            entries.append((key, value) if include_keys else value)
        return entries

    def copy(self):
        raw_items = dict.items(self)
        if self._task_vars or any(isinstance(value, _DelegatedTemplateValue) for _, value in raw_items):
            return _LazyMappingSnapshot(self, {key: _SnapshotBinding(value) for key, value in raw_items})
        return {k: self[k] for k in self}

    def __iter__(self):
        # Overriding __iter__ makes dict(view) and {**view} read through
        # __getitem__ instead of the raw storage on Python 3.6+ (Ansible's
        # _AnsibleLazyTemplateDict does the same).
        keys = dict.__iter__(self)
        if self._rt.templater._untrusted_task_interpolation is None:
            return keys
        return (self._rt.templater._observe_untrusted(key) for key in keys)

    def __repr__(self):
        # str()/repr() inside a template shows the rendered values.
        value = {key: self[key] for key in self}
        return repr(_finalize_file_value(value, preserve_omit=True) if self._check_materialized_members else value)

    __str__ = __repr__

    def __eq__(self, other):
        mine = {k: self[k] for k in dict.keys(self)}
        if isinstance(other, _LazyTplDict):
            other = {k: other[k] for k in dict.keys(other)}
        return mine == other

    def __ne__(self, other):
        return not self.__eq__(other)

    __hash__ = None


class _SnapshotBinding:
    """Distinguish inherited bindings from values written into a copy."""

    _resolved = False

    def __init__(self, value):
        self.source = value

    def resolve(self, read):
        if not self._resolved:
            self._value = read(self.source)
            self._resolved = True
        return self._value

    def raw_value(self):
        if (self._resolved and isinstance(self._value, (_LazyMappingSnapshot, _LazyListSnapshot))
                and self._value._inventory_snapshot):
            return self._value
        return self.source


def _container_snapshot(value, *, inventory):
    if type(value) is _LazyTplDict:
        bindings = {key: _SnapshotBinding(source) for key, source in dict.items(value)}
        return _LazyMappingSnapshot(value, bindings, inventory=inventory)
    if type(value) is _LazyTplList:
        return _LazyListSnapshot(value, [_SnapshotBinding(source) for source in list.__iter__(value)],
                                 inventory=inventory)
    return value


def _read_snapshot_member(container, value):
    if isinstance(value, _SnapshotBinding):
        def read(source):
            member = _read_lazy_member(container, source)
            if container._inventory_snapshot and type(source) in (dict, list):
                member = _container_snapshot(member, inventory=True)
            return member

        value = value.resolve(read)
    return container._rt.templater._observe_untrusted(value)


def _raw_inventory_member(container, value):
    """Read source data or a live view of an inherited nested container."""
    if isinstance(value, _SnapshotBinding):
        if type(value.source) in (dict, list):
            container._read_member(value)
        value = value.raw_value()
    if isinstance(value, (_LazyMappingSnapshot, _LazyListSnapshot)) and value._inventory_snapshot:
        return value._raw_view
    return value


class _RawSnapshotMapping(MutableMapping):
    """Access a snapshot's mapping as literal data while sharing its storage."""

    def __init__(self, owner):
        self._owner = owner

    def __getitem__(self, key):
        return _raw_inventory_member(self._owner, dict.__getitem__(self._owner, key))

    def __setitem__(self, key, value):
        self._owner[key] = value

    def __delitem__(self, key):
        del self._owner[key]

    def __iter__(self):
        return dict.__iter__(self._owner)

    def __len__(self):
        return len(self._owner)

    def popitem(self):
        key, value = dict.popitem(self._owner)
        return key, _raw_inventory_member(self._owner, value)

    def copy(self):
        return dict(self)

    def __repr__(self):
        return repr(self.copy())

    def __deepcopy__(self, memo):
        return _deepcopy_snapshot_data(self._owner, memo)


class _RawSnapshotList(MutableSequence):
    """Access a snapshot's list as literal data while sharing its storage."""

    def __init__(self, owner):
        self._owner = owner

    def __getitem__(self, index):
        value = list.__getitem__(self._owner, index)
        if isinstance(index, slice):
            return [_raw_inventory_member(self._owner, member) for member in value]
        return _raw_inventory_member(self._owner, value)

    def __setitem__(self, index, value):
        self._owner[index] = value

    def __delitem__(self, index):
        del self._owner[index]

    def __len__(self):
        return len(self._owner)

    def insert(self, index, value):
        self._owner.insert(index, value)

    def copy(self):
        return list(self)

    def reverse(self):
        list.reverse(self._owner)

    def sort(self, *, key=None, reverse=False):
        def raw_key(value):
            member = _raw_inventory_member(self._owner, value)
            return key(member) if key is not None else member

        list.sort(self._owner, key=raw_key, reverse=reverse)

    def __eq__(self, other):
        if not isinstance(other, (list, _RawSnapshotList)):
            return NotImplemented
        return len(self) == len(other) and _compare_list_members(self, other, operator.eq)

    def _compare_order(self, other, compare):
        if not isinstance(other, (list, _RawSnapshotList)):
            return NotImplemented
        return _compare_list_members(self, other, compare)

    def __lt__(self, other):
        return self._compare_order(other, operator.lt)

    def __le__(self, other):
        return self._compare_order(other, operator.le)

    def __gt__(self, other):
        return self._compare_order(other, operator.gt)

    def __ge__(self, other):
        return self._compare_order(other, operator.ge)

    def __add__(self, other):
        return list(self) + (list(other) if isinstance(other, _RawSnapshotList) else other)

    def __radd__(self, other):
        return other + list(self)

    def __mul__(self, count):
        return list(self) * count

    __rmul__ = __mul__

    def __repr__(self):
        return repr(self.copy())

    def __deepcopy__(self, memo):
        return _deepcopy_snapshot_data(self._owner, memo)


def _deepcopy_snapshot_data(value, memo):
    """Copy source data and snapshot writes without copying a Jinja scope."""
    from copy import deepcopy

    if isinstance(value, _SnapshotBinding):
        value = value.raw_value()
    if id(value) in memo:
        return memo[id(value)]
    if isinstance(value, dict):
        result = memo[id(value)] = {}
        result.update((deepcopy(key, memo), _deepcopy_snapshot_data(member, memo))
                      for key, member in dict.items(value))
    elif isinstance(value, list):
        result = memo[id(value)] = []
        result.extend(_deepcopy_snapshot_data(member, memo) for member in list.__iter__(value))
    else:
        return deepcopy(value, memo)
    return result


class _LazyMappingSnapshot(_LazyTplDict):
    """A shallow copy with deferred source bindings and ordinary dict writes."""

    def __init__(self, source, bindings, *, inventory=False):
        super().__init__(bindings, source._rt, source._render_ctx(), origin=source._origin, task_vars=source._task_vars)
        self._check_materialized_members = source._check_materialized_members
        self._task_binding = getattr(source, "_task_binding", None)
        self._cache_block_members = getattr(source, "_cache_block_members", False)
        self._lookup_member = source._lookup_member
        self._inventory_snapshot = inventory
        if inventory:
            self._raw_view = _RawSnapshotMapping(self)

    def _read_member(self, value):
        return _read_snapshot_member(self, value)

    def _mutation_value(self, key, value):
        return self._read_member(value)

    def copy(self):
        return _LazyMappingSnapshot(self, dict(dict.items(self)), inventory=self._inventory_snapshot)


class _HandlerNameVars(_LazyTplDict):
    """The host-independent vars available while matching a handler name."""

    def __init__(self, raw, rt, ctx):
        _LazyTplDict.__init__(self, raw, rt, ctx)
        self._resolving = set()

    def _resolve(self, key, value):
        if key in self._resolving:
            return _captured("Recursive loop detected in handler name variable: %s" % key)
        self._resolving.add(key)
        try:
            return super()._resolve(key, value)
        finally:
            self._resolving.remove(key)


class _PlayVarTemplate(str):
    """Source of a top-level play variable, resolved in the consuming context."""


class _TaskVarTemplate(str):
    """Source of a task variable that may need a loop binding."""


class _BlockVarTemplate(_TaskVarTemplate):
    """Inherited block alias resolved in the child task's context."""


def _is_deferred_block_var(value):
    return isinstance(value, _BlockVarTemplate) or (
        isinstance(value, (_LazyTplDict, _LazyTplList)) and vars(value).get("_block_vars", False))


class _DelegatedTemplateValue:
    """Read an agent variable or container member once, on demand."""

    def __init__(self, load, *, legacy_source=None):
        self._load = load
        self.legacy_source = legacy_source

    def resolve(self):
        if self._load is not None:
            self._value = self._load()
            self._load = None
        return self._value


class _StandaloneHostFactBinding:
    """Overlay delegated writes on a host's binding in the consuming scope."""

    def __init__(self, host, source, writes, merge_cached):
        self.host = host
        self.source = source
        self.writes = writes
        self.merge_cached = merge_cached

    def resolve(self, runtime, ctx, *, snapshot=False):
        resolved = self.source
        if isinstance(resolved, str):
            try:
                resolved = runtime.templater.render_string(resolved, ctx)
            except Exception:
                if not snapshot:
                    raise
                # A raw state frame can carry saved writes even when an
                # otherwise unread authored binding cannot be rendered.
                resolved = None
        target = dict(dict.items(resolved)) if isinstance(resolved, dict) else {}
        cached = target.get("ansible_facts")
        target.update(self.writes)
        if self.merge_cached and cached is not None and isinstance(self.writes.get("ansible_facts"), dict):
            target["ansible_facts"] = _StandaloneHostFactBinding(
                self.host, cached, self.writes["ansible_facts"], False)
        return target


class _StandaloneHostVarsBinding:
    """Replay delegated writes when a templated hostvars mapping is read."""

    def __init__(self, source, current=None, default=None):
        self.source = source
        self.current = current
        self.default = default

    def resolve(self, runtime, ctx, *, snapshot=False, strict=False):
        try:
            source = runtime.templater.resolve_variable("hostvars", self.source, ctx, strict=strict)
        except Exception:
            if not snapshot:
                raise
            source = None
        hostvars = runtime._overlay_standalone_delegated_hostvars(source)
        view = _LazyTplDict(hostvars, runtime, ctx)
        if self.current is not None:
            entry = view.get(runtime.host)
            base = dict(dict.items(entry)) if isinstance(entry, dict) and entry else self.default or {}
            current = {**base, **self.current}
            if isinstance(self.current, _TaskHostVars):
                order = tuple(dict.fromkeys((*base, *self.current.key_order)))
                current = _TaskHostVars(current, self.current.task_bindings, order)
            hostvars[runtime.host] = current
            dict.__setitem__(view, runtime.host, current)
        return view


_CONTROLLER_VAULT_ERROR = "could not serialize selected vars file value: Vault value is undecryptable"


class _UnavailableControllerVaultError(VarsFilesError):
    pass


class _UnavailableControllerVault(_DelegatedTemplateValue):
    def __init__(self):
        super().__init__(self._unavailable)

    @staticmethod
    def _unavailable():
        raise _UnavailableControllerVaultError(_CONTROLLER_VAULT_ERROR)


class _LoopVarsSnapshot(dict):
    """The task's magic vars mapping before its loop bindings were applied."""


class _TaskHostVars(dict):
    """Current-host values whose deferred task bindings share the render scope."""

    def __init__(self, values, task_bindings, key_order):
        super().__init__(values)
        self.task_bindings = task_bindings
        self.key_order = key_order


class _PlayVarScope(dict):
    """Cache referenced play templates for a single Jinja evaluation."""

    def __init__(self, ctx, templater, strict):
        super().__init__(ctx)
        self.templater = templater
        self.strict = strict
        self.resolving = set()
        self.resolved = {}
        self.resolved_task = {}
        self.task_containers = {}
        self.active_task_bindings = []
        self.resolved_snapshot = {}
        if _LEGACY_SETUP_TEMPLATE in ctx:
            view = _PlayVarView
        elif ctx.get(_DEFER_LOOKUP_NAMES) or any(isinstance(value, _DelegatedTemplateValue) for value in ctx.values()):
            view = _DeferredPlayVarView
        else:
            view = _ModernPlayVarView if _core_at_least(2, 19) else _PlayVarView
        snapshot = ctx.get("vars")
        self["vars"] = view(snapshot if isinstance(snapshot, _LoopVarsSnapshot) else _vars_snapshot(ctx), self)

    def __getitem__(self, key):
        value = dict.__getitem__(self, key)
        if isinstance(value, (_LazyTplDict, _LazyTplList)) and value._dynamic:
            return self.templater.resolve_variable(key, value, self, strict=self.strict)
        if not isinstance(value, _PlayVarTemplate):
            return value
        if key in self.resolving:
            return _captured("Recursive loop detected in play variable: %s" % key)
        if key not in self.resolved:
            self.resolving.add(key)
            try:
                self.resolved[key] = self.templater.render_string(
                    value, self, strict=self.strict)
            finally:
                self.resolving.remove(key)
        return self.templater._observe_untrusted(self.resolved[key])

    def get(self, key, default=None):
        return self[key] if key in self else default


class _LookupVars(dict):
    """Lookup plugin variables with deferred task aliases resolved on access."""

    def __init__(self, ctx, templater):
        super().__init__(ctx)
        self.ctx = ctx
        self.templater = templater

    def __getitem__(self, key):
        return self._resolve(key, dict.__getitem__(self, key))

    def _resolve(self, key, value):
        if isinstance(value, (_TaskVarTemplate, _DelegatedTemplateValue, _StandaloneHostVarsBinding)) or (
                isinstance(value, (_LazyTplDict, _LazyTplList)) and value._dynamic) or (
                key == "hostvars" and isinstance(self.ctx, _PlayVarScope) and self.ctx.get(_DEFER_LOOKUP_NAMES)):
            return self.templater.resolve_variable(key, value, self.ctx)
        return self.templater._observe_untrusted(value)

    def __iter__(self):
        return dict.__iter__(self)

    def get(self, key, default=None):
        return self[key] if key in self else default

    def pop(self, key, *default):
        if key in self:
            return self._resolve(key, dict.pop(self, key, *default))
        return dict.pop(self, key, *default)

    def popitem(self):
        key, value = dict.popitem(self)
        return key, self._resolve(key, value)

    def setdefault(self, key, default=None):
        if key in self:
            return self[key]
        return dict.setdefault(self, key, default)

    def items(self):
        return [(key, self[key]) for key in self]

    def values(self):
        return [self[key] for key in self]

    def copy(self):
        return dict(self.items())


class _PlayVarView(dict):
    """The finite public vars mapping for a lazy play-variable scope."""

    _preserve_legacy_sources = True

    def __init__(self, snapshot, scope, loop_snapshot=False, *, resolve_setup_vars=False):
        super().__init__(snapshot)
        self.scope = scope
        self._resolve_setup_vars = resolve_setup_vars
        self._loop_snapshot = loop_snapshot or isinstance(snapshot, _LoopVarsSnapshot)
        self._templates = {}
        if self._preserve_legacy_sources and not _core_at_least(2, 19):
            for key, value in snapshot.items():
                if isinstance(value, (_PlayVarTemplate, _TaskVarTemplate)):
                    if self._loop_snapshot or isinstance(value, _PlayVarTemplate):
                        self._templates[key] = value
                    self[key] = str(value)
        if "vars" in snapshot and not isinstance(snapshot["vars"], _PlayVarView):
            self["vars"] = type(self)(snapshot["vars"], scope, self._loop_snapshot)

    def __getitem__(self, key):
        return self._read_variable(key, dict.__getitem__(self, key))

    def _read_variable(self, key, value):
        if key == "vars":
            return value
        if self._resolve_setup_vars:
            resolved = self.scope.templater.resolve_variable(key, self.scope[key], self.scope, strict=self.scope.strict)
            return _mark_unsafe(resolved, preserve_views=True, fail_on_undefined=True)
        if _LEGACY_SETUP_TEMPLATE in self.scope:
            return value
        source = self._templates.get(key, value)
        if isinstance(source, _PlayVarTemplate) and _legacy_templating():
            return _UnsafeText(source)
        if not self._loop_snapshot:
            return self.scope.templater.resolve_variable(key, self.scope[key], self.scope, strict=self.scope.strict)
        value = self._templates.get(key, value)
        cache_key = (key, id(value))
        if cache_key not in self.scope.resolved_snapshot:
            if isinstance(value, _PlayVarTemplate) and value is dict.get(self.scope, key):
                resolved = self.scope[key]
            else:
                resolved = self.scope.templater.resolve_variable(key, value, self.scope, strict=self.scope.strict)
            self.scope.resolved_snapshot[cache_key] = value, resolved
        return self.scope.templater._observe_untrusted(self.scope.resolved_snapshot[cache_key][1])

    def get(self, key, default=None):
        return self[key] if key in self else default

    def items(self):
        if self._resolve_setup_vars:
            return {key: self[key] for key in self}.items()
        return dict.items(self)

    def values(self):
        if self._resolve_setup_vars:
            return {key: self[key] for key in self}.values()
        return dict.values(self)

    def copy(self):
        return _jinja_dict(self)


class _ModernPlayVarView(_PlayVarView):
    """Expose resolved values through Python's mapping operations."""

    def __iter__(self):
        return dict.__iter__(self)

    def items(self):
        for key in self:
            yield key, self[key]

    def values(self):
        for _, value in self.items():
            yield value

    def __eq__(self, other):
        if isinstance(other, _PlayVarView):
            other = dict(other.items())
        return dict(self.items()) == other

    def __ne__(self, other):
        return not self == other

    def __repr__(self):
        return repr(dict(self.items()))

    __str__ = __repr__


class _LookupHostVars(_LazyTplDict):
    """Mark the result of the vars lookup as data on first access to each host."""

    def __init__(self, hostvars):
        def read(host):
            value = hostvars[host]
            if isinstance(value, _HostVarView):
                view = value.copy()
                view._resolved_values = {}
                view._mark_lookup_data = True
                view._lookup_seen = {}
                return view
            return _mark_lookup_member(value, hostvars._rt, hostvars._ctx, {})

        sources = {host: _DelegatedTemplateValue(lambda host=host: read(host)) for host in hostvars}
        super().__init__(sources, hostvars._rt, hostvars._render_ctx())


def _mark_lookup_member(value, rt, ctx, seen):
    """Mark hostvars data as each member is read by the template."""
    if id(value) in seen:
        return seen[id(value)][1]

    if isinstance(value, dict):
        def defer(key, binding):
            def read():
                member = value._resolve(key, binding) if isinstance(value, _LazyTplDict) else binding
                return _mark_lookup_member(member, rt, ctx, seen)

            return _DelegatedTemplateValue(read)

        result = _LazyTplDict({_mark_unsafe(key): defer(key, binding)
                              for key, binding in dict.items(value)}, rt, ctx)
    elif isinstance(value, list):
        def defer(binding):
            def read():
                member = value._read_member(binding) if isinstance(value, _LazyTplList) else binding
                return _mark_lookup_member(member, rt, ctx, seen)

            return _DelegatedTemplateValue(read)

        result = _LazyTplList([defer(binding) for binding in list.__iter__(value)], rt, ctx, delegated=True)
    elif isinstance(value, tuple):
        return tuple(_mark_lookup_member(member, rt, ctx, seen) for member in value)
    else:
        return _mark_unsafe(value)
    result._lookup_member = True
    seen[id(value)] = value, result
    return result


class _HostVarView(_LazyTplDict):
    """Keep hostvars entries lazy until the template reads them."""

    def copy(self):
        # Copy the current bindings without resolving them or rebuilding the
        # view from its original host data. Preserve its existing resolver.
        raw = (dict(dict.items(self)) if self._resolved_values is not None else
               {key: _SnapshotBinding(value) for key, value in dict.items(self)})
        view = dict.__new__(type(self))
        view.__dict__.update(self.__dict__)
        view._written_keys = self._written_keys.copy()
        view._raw = raw
        if view._resolved_values is None:
            view._resolved_values = {}
        dict.__init__(view, raw)
        return view

    _resolved_values = None
    _mark_lookup_data = False

    def __getitem__(self, key):
        return self._resolve(key, dict.__getitem__(self, key))

    def _resolve(self, key, value):
        templater = self._rt.templater
        if self._resolved_values is None:
            result = self._read_host_value(key, value)
        elif not isinstance(value, _SnapshotBinding):
            result = templater._observe_untrusted(value)
        else:
            source = value.source
            binding = key, id(source)
            if binding not in self._resolved_values:
                result = self._read_host_value(key, source)
                if self._mark_lookup_data:
                    result = _mark_lookup_member(result, self._rt, self._ctx, self._lookup_seen)
                self._resolved_values[binding] = source, result
            result = templater._observe_untrusted(self._resolved_values[binding][1])
        converted = templater._custom_plugin_args
        return _custom_plugin_arg(result, converted) if converted is not None else result

    def _mutation_value(self, key, value):
        if self._resolved_values is not None:
            return self._resolve(key, value)
        return super()._mutation_value(key, value)

    def _read_host_value(self, key, value):
        return _read_lazy_member(self, value)

class _TaskHostVarView(_HostVarView):
    """Resolve current-host bindings with hostvars' rendered iteration rules."""

    def __init__(self, host, scope):
        bindings = {key: value for key, value in host.task_bindings.items()
                    if not self._uses_inventory(scope, key, value)}
        ordered = {key: bindings[key] if key in bindings else host[key]
                   for key in host.key_order if key in bindings or key in host}
        super().__init__(ordered, scope.templater._runtime, scope)
        self._host = host

    @staticmethod
    def _uses_inventory(scope, key, value):
        return key in scope.active_task_bindings or (
            isinstance(value, _TaskVarTemplate) and (key, value) in scope.templater._resolving)

    def _read_host_value(self, key, value):
        templater = self._ctx.templater
        # A task alias can read the inventory value it shadows.
        if self._uses_inventory(self._ctx, key, value):
            if key not in self._host:
                raise KeyError(key)
            value = self._host[key]
        return templater.resolve_variable(key, value, self._ctx, strict=self._ctx.strict)

    def _mutation_value(self, key, value):
        return self._resolve(key, value)


class _LazyMappingEntries(MutableSequence):
    """Keep mapping entries indexable while rendering only the values read."""

    def __init__(self, mapping, *, include_keys):
        self._mapping = mapping
        self._include_keys = include_keys
        self._sources = dict(dict.items(mapping))
        self._keys = tuple(self._sources)
        self._entries = {}
        self._values = None

    def _entry(self, key):
        if key not in self._entries:
            value = self._mapping._resolve(key, self._sources[key])
            self._entries[key] = (key, value) if self._include_keys else value
        return self._observe_entry(self._entries[key])

    def _observe_entry(self, value):
        observe = self._mapping._rt.templater._observe_untrusted
        if self._include_keys and isinstance(value, tuple):
            for member in value:
                observe(member)
        else:
            observe(value)
        return value

    def _materialize(self):
        if self._values is None:
            self._values = list(self)
        return self._values

    def __len__(self):
        return len(self._keys if self._values is None else self._values)

    def __iter__(self):
        index = 0
        while index < len(self):
            yield self[index]
            index += 1

    def __reversed__(self):
        def iterate(index):
            while 0 <= index < len(self):
                yield self[index]
                index -= 1

        return iterate(len(self) - 1)

    def __contains__(self, item):
        if self._values is not None:
            return super().__contains__(item)
        if not self._include_keys:
            return super().__contains__(item)
        if not isinstance(item, tuple) or len(item) != 2:
            return False
        key, expected = item
        try:
            present = key in self._sources
        except TypeError:
            return False
        if not present:
            return False
        _, value = self._entry(key)
        return value is expected or value == expected

    def __getitem__(self, index):
        if self._values is not None:
            value = self._values[index]
            if isinstance(index, slice):
                return [self._observe_entry(entry) for entry in value]
            return self._observe_entry(value)
        if isinstance(index, slice):
            return [self._entry(key) for key in self._keys[index]]
        return self._entry(self._keys[index])

    def __setitem__(self, index, value):
        self._materialize()[index] = value

    def __delitem__(self, index):
        del self._materialize()[index]

    def insert(self, index, value):
        self._materialize().insert(index, value)

    def copy(self):
        return list(self)

    def sort(self, *, key=None, reverse=False):
        self._materialize().sort(key=key, reverse=reverse)

    def __add__(self, other):
        return list(self) + (list(other) if isinstance(other, _LazyMappingEntries) else other)

    def __radd__(self, other):
        return other + list(self)

    def __mul__(self, count):
        return list(self) * count

    __rmul__ = __mul__

    def __imul__(self, count):
        values = self._materialize()
        values *= count
        return self

    def __eq__(self, other):
        if not isinstance(other, (list, _LazyMappingEntries)):
            return NotImplemented
        return len(self) == len(other) and _compare_list_members(self, other, operator.eq)

    def _compare_order(self, other, compare):
        if not isinstance(other, (list, _LazyMappingEntries)):
            return NotImplemented
        return _compare_list_members(self, other, compare)

    def __lt__(self, other):
        return self._compare_order(other, operator.lt)

    def __le__(self, other):
        return self._compare_order(other, operator.le)

    def __gt__(self, other):
        return self._compare_order(other, operator.gt)

    def __ge__(self, other):
        return self._compare_order(other, operator.ge)

    def __repr__(self):
        return repr(list(self))


class _DeferredVarItems(ItemsView):
    def __iter__(self):
        for key in self._mapping:
            yield key, self._mapping.iteration_value(key)

    def __contains__(self, item):
        if not isinstance(item, tuple) or len(item) != 2:
            return False
        key, value = item
        if key not in self._mapping:
            return False
        current = self._mapping.iteration_value(key)
        return current is value or current == value


class _DeferredVarValues(ValuesView):
    def __iter__(self):
        for _, value in self._mapping.items():
            yield value

    def __contains__(self, value):
        return any(current is value or current == value for current in self)


class _DeferredPlayVarView(_ModernPlayVarView):
    """Read deferred agent and controller aliases through the magic vars mapping."""

    _preserve_legacy_sources = False
    _is_snapshot = False

    def __init__(self, snapshot, scope, loop_snapshot=False):
        super().__init__(snapshot, scope, loop_snapshot)
        self._legacy_iteration = not _core_at_least(2, 19)

    def __getitem__(self, key):
        return self._resolve(key, dict.__getitem__(self, key))

    def _resolve(self, key, value):
        if self._is_snapshot:
            if isinstance(value, _SnapshotBinding):
                def read(source):
                    member = self._resolve_inherited(key, source)
                    return _container_snapshot(member, inventory=True) if type(source) in (dict, list) else member

                value = value.resolve(read)
            return self.scope.templater._observe_untrusted(value)
        return self._resolve_inherited(key, value)

    def _resolve_inherited(self, key, value):
        if self._loop_snapshot:
            return self._read_variable(key, value)
        if key == "vars":
            return value
        if isinstance(value, _PlayVarTemplate) and _legacy_templating():
            return _UnsafeText(value)
        if isinstance(value, _PlayVarTemplate) and value is dict.get(self.scope, key):
            return self.scope[key]
        return self.scope.templater.resolve_variable(key, value, self.scope, strict=self.scope.strict)

    def iteration_value(self, key):
        if not self._legacy_iteration:
            return self[key]
        source = dict.__getitem__(self, key)
        if self._is_snapshot:
            if not isinstance(source, _SnapshotBinding):
                return self.scope.templater._observe_untrusted(source)
            if type(source.source) in (dict, list):
                resolved = self._resolve(key, source)
                if isinstance(resolved, (_LazyMappingSnapshot, _LazyListSnapshot)) and resolved._inventory_snapshot:
                    return resolved._raw_view
            source = source.source
        # Legacy iteration still exposes play template source, while accessed
        # containers retain their mutations in the snapshot.
        if isinstance(source, (_PlayVarTemplate, _BlockVarTemplate)):
            return str(source)
        if isinstance(source, _DelegatedTemplateValue) and source.legacy_source is not None:
            return source.legacy_source
        if isinstance(source, (_TaskVarTemplate, _DelegatedTemplateValue)) or (
                isinstance(source, (_LazyTplDict, _LazyTplList)) and source._task_vars):
            return self[key]
        return source

    def items(self):
        return _DeferredVarItems(self)

    def values(self):
        return _DeferredVarValues(self) if self._legacy_iteration else ValuesView(self)

    def copy(self):
        raw = (dict(dict.items(self)) if self._is_snapshot else
               {key: _SnapshotBinding(value) for key, value in dict.items(self)})
        view = dict.__new__(type(self))
        view.__dict__.update(self.__dict__)
        view._is_snapshot = True
        dict.__init__(view, raw)
        return view

    def __deepcopy__(self, memo):
        return _deepcopy_snapshot_data(self, memo)

    def pop(self, key, *default):
        if key in self:
            return self._resolve(key, dict.pop(self, key, *default))
        return dict.pop(self, key, *default)

    def popitem(self):
        key, value = dict.popitem(self)
        return key, self._resolve(key, value)

    def setdefault(self, key, default=None):
        if key in self:
            return self[key]
        return dict.setdefault(self, key, default)


def _compare_list_members(left, right, compare):
    # Index only shared positions so a surplus deferred member stays unread.
    left_len, right_len = len(left), len(right)
    for index in range(min(left_len, right_len)):
        first, second = left[index], right[index]
        if first is second or first == second:
            continue
        return False if compare is operator.eq else compare(first, second)
    return compare(left_len, right_len)


class _LazyTplList(list):
    """A vars list whose items render only when accessed."""

    _lookup_member = False

    def __init__(self, raw, rt, ctx, dynamic=False, origin=None, task_vars=False, *, delegated=False):
        list.__init__(self, raw)
        self._raw = raw
        self._rt = rt
        self._ctx = ctx
        self._origin = ctx if origin is None else origin
        self._dynamic = dynamic
        self._task_vars = task_vars
        self._delegated = delegated

    def _render_ctx(self):
        if not self._dynamic:
            return self._ctx
        ctx = dict(self._ctx)
        ctx.update(self._rt.vars)
        self._rt._pin_magic_vars(ctx)
        return ctx

    def __getitem__(self, i):
        v = list.__getitem__(self, i)
        if isinstance(i, slice):
            return [self._read_member(x) for x in v]
        return self._read_member(v)

    def _read_member(self, value):
        return _read_lazy_member(self, value)

    def __iter__(self):
        for v in list.__iter__(self):
            yield self._read_member(v)

    def pop(self, index=-1):
        value = list.pop(self, index)
        if self._task_vars or self._lookup_member:
            return self._read_member(value)
        return _observe_container_value(value, self._rt, self._render_ctx)

    def copy(self):
        values = list.copy(self)
        if self._delegated or self._task_vars:
            return _LazyListSnapshot(self, [_SnapshotBinding(value) for value in values])
        return _observe_container_value(values, self._rt, self._render_ctx)

    def remove(self, item):
        if not self._uses_lazy_members():
            return list.remove(self, item)
        for index, value in enumerate(self):
            if value is item or value == item:
                del self[index]
                return
        raise ValueError("list.remove(x): x not in list")

    def sort(self, *, key=None, reverse=False):
        if self._delegated or self._task_vars:
            self[:] = list(self)
        list.sort(self, key=key, reverse=reverse)

    def _uses_lazy_members(self):
        return self._delegated or self._task_vars

    def _compares_resolved_items(self, other):
        return isinstance(other, list) and (self._uses_lazy_members() or (
            isinstance(other, _LazyTplList) and other._uses_lazy_members()))

    def _compare_order(self, other, compare, raw_compare):
        if self._compares_resolved_items(other):
            return _compare_list_members(self, other, compare)
        return raw_compare(self, other)

    def __lt__(self, other):
        return self._compare_order(other, operator.lt, list.__lt__)

    def __le__(self, other):
        return self._compare_order(other, operator.le, list.__le__)

    def __gt__(self, other):
        return self._compare_order(other, operator.gt, list.__gt__)

    def __ge__(self, other):
        return self._compare_order(other, operator.ge, list.__ge__)

    def __eq__(self, other):
        if isinstance(other, _LazyMappingEntries):
            return NotImplemented
        if self._compares_resolved_items(other):
            return len(self) == len(other) and _compare_list_members(self, other, operator.eq)
        return list(iter(self)) == (list(iter(other)) if isinstance(other, _LazyTplList) else other)

    # list's C-level operations read the raw storage; render first, like
    # Ansible's _AnsibleLazyTemplateList.
    def __contains__(self, item):
        return item in iter(self)

    def __reversed__(self):
        return reversed(list(iter(self)))

    def __add__(self, other):
        if isinstance(other, _LazyTplList):
            other = list(iter(other))
        return list(iter(self)) + other

    def __radd__(self, other):
        if not isinstance(other, list):
            return NotImplemented
        return list(other) + list(iter(self))

    def __mul__(self, other):
        return list.__mul__(list(iter(self)), other)

    __rmul__ = __mul__

    def index(self, *args):
        if not 1 <= len(args) <= 3:
            return [].index(*args)
        value = args[0]
        start = operator.index(args[1]) if len(args) > 1 else 0
        stop = operator.index(args[2]) if len(args) > 2 else None
        initial_length = len(self)
        index = max(0, initial_length + start) if start < 0 else start
        if stop is not None and stop < 0:
            stop += initial_length
        while index < len(self) and (stop is None or index < stop):
            member = self[index]
            if member is value or member == value:
                return index
            index += 1
        raise ValueError("%r is not in list" % (value,))

    def count(self, item):
        return list(iter(self)).count(item)

    def __repr__(self):
        value = list(self)
        return repr(_finalize_file_value(value, preserve_omit=True)
                    if self._delegated and _core_at_least(2, 19) else value)

    __str__ = __repr__

    def __ne__(self, other):
        equal = self.__eq__(other)
        return NotImplemented if equal is NotImplemented else not equal

    __hash__ = None


class _LazyListSnapshot(_LazyTplList):
    """A shallow copy that resolves inherited list members on demand."""

    def __init__(self, source, bindings, *, inventory=False):
        super().__init__(bindings, source._rt, source._render_ctx(), origin=source._origin,
                         task_vars=source._task_vars, delegated=source._delegated)
        self._task_binding = getattr(source, "_task_binding", None)
        self._cache_block_members = getattr(source, "_cache_block_members", False)
        self._lookup_member = source._lookup_member
        self._inventory_snapshot = inventory
        if inventory:
            self._raw_view = _RawSnapshotList(self)

    def _read_member(self, value):
        return _read_snapshot_member(self, value)

    def pop(self, index=-1):
        return self._read_member(list.pop(self, index))

    def _uses_lazy_members(self):
        return True

    def sort(self, *, key=None, reverse=False):
        bindings = list.copy(self)
        resolved = {id(value): self._read_member(value) for value in bindings}

        def resolved_key(value):
            member = resolved[id(value)] if id(value) in resolved else self._read_member(value)
            return key(member) if key is not None else member

        list.sort(self, key=resolved_key, reverse=reverse)

    def copy(self):
        return _LazyListSnapshot(self, list.copy(self), inventory=self._inventory_snapshot)


class _LazyTplTuple(tuple):
    """A tuple whose members are observed when a conditional reads them."""

    def __new__(cls, raw, rt, ctx):
        view = tuple.__new__(cls, raw)
        view._rt = rt
        view._ctx = ctx
        return view

    def __getitem__(self, index):
        return _lazy_wrap(tuple.__getitem__(self, index), self._rt, self._ctx)

    def __iter__(self):
        for value in tuple.__iter__(self):
            yield _lazy_wrap(value, self._rt, self._ctx)

    def __reversed__(self):
        return (self[index] for index in range(len(self) - 1, -1, -1))

    def __eq__(self, other):
        return tuple(iter(self)) == (tuple(iter(other)) if isinstance(other, _LazyTplTuple) else other)

    def __ne__(self, other):
        return not self == other

    def __contains__(self, value):
        return value in iter(self)

    def __add__(self, other):
        if isinstance(other, _LazyTplTuple):
            other = tuple(iter(other))
        return tuple.__add__(tuple(iter(self)), other)

    def __radd__(self, other):
        if not isinstance(other, tuple):
            return NotImplemented
        return other + tuple(iter(self))

    def __mul__(self, count):
        return tuple.__mul__(tuple(iter(self)), count)

    __rmul__ = __mul__

    def __lt__(self, other):
        return tuple.__lt__(tuple(iter(self)), tuple(iter(other)) if isinstance(other, _LazyTplTuple) else other)

    def __le__(self, other):
        return tuple.__le__(tuple(iter(self)), tuple(iter(other)) if isinstance(other, _LazyTplTuple) else other)

    def __gt__(self, other):
        return tuple.__gt__(tuple(iter(self)), tuple(iter(other)) if isinstance(other, _LazyTplTuple) else other)

    def __ge__(self, other):
        return tuple.__ge__(tuple(iter(self)), tuple(iter(other)) if isinstance(other, _LazyTplTuple) else other)

    def __hash__(self):
        return hash(tuple(iter(self)))

    def index(self, *args):
        return tuple(iter(self)).index(*args)

    def count(self, value):
        return tuple(iter(self)).count(value)

    def __repr__(self):
        return repr(tuple(iter(self)))

    __str__ = __repr__


def _jinja_dict(*args, **kwargs):
    # Python 3.5's dict(view) may copy a dict subclass's raw storage.
    if args and isinstance(args[0], (_LazyTplDict, _PlayVarView)):
        args = (args[0].items(),) + args[1:]
    return dict(*args, **kwargs)


def _type_name(value):
    """type_debug: internal wrappers report the builtin type they stand for."""
    for internal, name in ((_LazyTplDict, "dict"), (_PlayVarView, "dict"), (_RawSnapshotMapping, "dict"),
                           (_LazyTplList, "list"), (_LazyMappingEntries, "list"), (_RawSnapshotList, "list"),
                           (_LazyTplTuple, "tuple"),
                           (_DeferredVarItems, "ItemsView"), (_DeferredVarValues, "ValuesView")):
        if isinstance(value, internal):
            return name
    if isinstance(value, _LegacyNativeUnsafeText):
        return "NativeJinjaUnsafeText"
    if isinstance(value, _LegacyNativeText):
        return "NativeJinjaText"
    if type(value) in (_FactKeyTemplate, _UnsafeText, _UnsafeTemplate, _UntrustedConditionValue,
                       _TrustedAsTemplateValue, _AuthoredNativeFactText):
        return "str"
    return type(value).__name__


def _type_debug(value):
    if isinstance(value, _LegacyPlainLookupText):
        return "str"
    if (not isinstance(value, _LegacyNativeUnsafeText)
            and isinstance(value, (_UnsafeTemplate, _UntrustedConditionValue))
            and _legacy_templating()):
        return "AnsibleUnsafeText"
    return _type_name(value)


def _concretize(value):
    """Consume lazy iterators (selectattr/map/... results) so errors surface at
    template time, like Ansible's templar does."""
    import types
    if isinstance(value, (types.GeneratorType, map, filter)) or type(value) in (
            ItemsView, ValuesView, _DeferredVarItems, _DeferredVarValues, _LazyMappingEntries):
        return list(value)
    return value


def _contains_datetime_value(value):
    pending = [value]
    seen = set()
    while pending:
        item = pending.pop()
        if isinstance(item, (_dt.date, _dt.time, _dt.timedelta)):
            return True
        if type(item) in (dict, list, tuple) and id(item) not in seen:
            seen.add(id(item))
            if type(item) is dict:
                pending.extend(item.keys())
                pending.extend(item.values())
            else:
                pending.extend(item)
    return False


def _legacy_unsafe_preserves_type():
    # These releases made unsafe text retain its type across string operations.
    return (_core_at_least(2, 16, 1)
            or (_core_at_least(2, 15, 7) and not _core_at_least(2, 16))
            or (_core_at_least(2, 14, 12) and not _core_at_least(2, 15)))


def _finalize_legacy_native_text(value, source):
    import ast

    if not isinstance(value, str) or isinstance(value, _Omit):
        return value
    if not isinstance(value, _LegacyNativeText):
        try:
            parsed = ast.literal_eval(ast.parse(value, mode="eval"))
        except (TypeError, ValueError, SyntaxError, MemoryError):
            pass
        else:
            if not isinstance(parsed, str):
                return _mark_unsafe(parsed, condition_text=isinstance(value, _UntrustedConditionValue))
            # Starting with Core 2.14.1, native concatenation restores quotes
            # when a Python literal evaluates to text.
            if _core_at_least(2, 14, 1):
                parsed = value[0] + parsed + value[0]
            value = type(value)(parsed)
    return _restore_legacy_native_newlines(value, source)


def _restore_legacy_native_newlines(value, source):
    if not isinstance(value, str) or isinstance(value, _Omit):
        return value
    missing = (len(source) - len(source.rstrip("\n"))) - (len(value) - len(value.rstrip("\n")))
    if missing > 0:
        padded = value + "\n" * missing
        if isinstance(value, _LegacyNativeUnsafeText):
            if _legacy_unsafe_preserves_type():
                return _TypePreservingLegacyNativeUnsafeText(padded)
            return _UntrustedConditionValue(padded)
        return type(value)(padded) if isinstance(value, _NO_TEMPLATE) else padded
    if isinstance(value, _LegacyNativeUnsafeText):
        return _legacy_native_text(value, unsafe=True)
    return value


class _KeywordOmit:
    def __repr__(self):
        return "<<Omit>>"


_KEYWORD_OMIT = _KeywordOmit()


def _keyword_omit_value(value, ctx):
    return _KEYWORD_OMIT if isinstance(value, _Omit) and ctx.get(_CHECK_MODE_TEMPLATE) is True else value


def _string_filter(value):
    if isinstance(value, _Omit):
        # Jinja's string filter preserves str subclasses, but Core's modern
        # omit sentinel becomes ordinary text when explicitly converted.
        return "<<Omit>>"
    return jinja2.filters.FILTERS["string"](value)


def _concat_keyword_segments(nodes):
    preserve_none = not _core_at_least(2, 19, 1)
    parts = [_KEYWORD_OMIT if isinstance(part, _Omit) else part
             for part in nodes if preserve_none or part is not None]
    if len(parts) < 2:
        return parts[0] if parts else None
    return "".join(map(str, _native_output_value(parts)))


def _native_output_value(value, plain_strings=False, seen=None):
    """Materialize the members of a native template segment before stringification."""
    if seen is None:
        seen = {}
    original = value
    if id(original) in seen:
        return seen[id(original)][1]
    value = _concretize(value)
    if isinstance(value, (KeysView, type({}.keys()))):
        value = list(value)
    if isinstance(value, (dict, _RawSnapshotMapping)):
        result = {
            (str(key) if plain_strings and isinstance(key, str) else _fail_on_undef(key)):
            _native_output_value(member, plain_strings, seen)
            for key, member in value.items()
            if not isinstance(member, _Omit) and member is not _KEYWORD_OMIT
        }
    elif isinstance(value, (list, tuple, _RawSnapshotList)):
        result = [_native_output_value(member, plain_strings, seen) for member in value
                  if not isinstance(member, _Omit) and member is not _KEYWORD_OMIT]
    else:
        return str(value) if plain_strings and isinstance(value, str) else _fail_on_undef(value)
    # Lazy containers can create temporary wrappers while materializing members.
    seen[id(original)] = (original, result)
    return result


def _concat_legacy_keyword_segments(nodes):
    parts = list(nodes)
    if not parts:
        return None
    value = parts[0] if len(parts) == 1 else "".join(map(str, parts))
    return _finalize_legacy_native_text(value, "")


def _concat_legacy_jinja_capture(nodes):
    import ast

    parts = list(nodes)
    if not parts:
        return None
    value = parts[0] if len(parts) == 1 else "".join(map(str, parts))
    if isinstance(value, str):
        try:
            return ast.literal_eval(ast.parse(value, mode="eval"))
        except (ValueError, SyntaxError, MemoryError):
            pass
    return value


def _finalize_text_segment(context, value):
    if value is None:
        config = context.get("__ansiroll_controller_config") or {}
        native = _legacy_templating() and config.get("DEFAULT_JINJA2_NATIVE") is True
        # Ansible 2.12 replaces the native finalizer for template files.
        # Other legacy versions preserve native None stringification here.
        text_finalizer = context.get(_TEMPLATE_FILE_TEXT) and _core_at_least(2, 12) and not _core_at_least(2, 13)
        if not native or text_finalizer:
            return ""
    return _concretize(value)


class _CapturedTemplateError(jinja2.UndefinedError):
    """A template failure represented lazily as an undefined object."""


class _SetupLookupMarker(jinja2.StrictUndefined):
    """A setup lookup failure that can be discarded without using it."""

    def __init__(self, message):
        super().__init__(hint=message, exc=_CapturedTemplateError)


def _preserve_setup_lookup_marker(fn):
    @wraps(fn)
    def checked(*args, **kwargs):
        # Predicates such as "is none" could otherwise turn an error into
        # a boolean without ever accessing the marker.
        for value in (*args, *kwargs.values()):
            if isinstance(value, _SetupLookupMarker):
                return value
        return fn(*args, **kwargs)

    return checked


def _captured(msg, *, missing=False):
    """An error captured as an Undefined: raises with `msg` when actually used
    (strict: even stringification raises), but inspectable via
    `ansible._protomatter.dump_object` (like Ansible 2.19's captured errors)."""
    error_type = jinja2.UndefinedError if missing else _CapturedTemplateError
    return jinja2.StrictUndefined(hint=msg, exc=error_type)


def _raise_captured_template_error(value):
    if _is_undef(value) and value._undefined_exception is _CapturedTemplateError:
        value._fail_with_undefined_error()


def _preserve_captured_errors(function):
    def checked(value, *args, **kwargs):
        if isinstance(value, _SetupLookupMarker):
            return value
        _raise_captured_template_error(value)
        return function(value, *args, **kwargs)

    return checked


def _dump_object(v):
    if _is_undef(v):
        msg = getattr(v, "_undefined_hint", None) or "undefined value"
        return {"exception": {"message": msg}}
    return {"value": v}


def _jinja_undef(hint=None):
    if hint is not None and not isinstance(hint, str):
        return _captured("The undef() hint argument must be of type 'str', got %r"
                         % type(hint).__name__)
    return _captured(hint or "Mandatory variable has not been overridden", missing=True)


def _plugin_list_sorting(value):
    # CPython hides the contents and sets allocated to -1 during sort.
    # A callback must see the previous bindings, and refreshing the
    # temporary list would make Python report a mutation during the sort.
    return (type(value) is list and sys.implementation.name == "cpython"
            and value.__sizeof__() < [].__sizeof__())


class _PluginInventoryArgument:
    """Give Python plugins a built-in container and retain its lazy bindings."""

    def __init__(self, view):
        self.view = view
        self.owner = view._owner if isinstance(view, (_RawSnapshotMapping, _RawSnapshotList)) else view
        self.value = {} if isinstance(self.owner, dict) else []
        self.previous = None
        self.previous_bindings = None
        self.populating = False

    def populate(self, converted, previous):
        if self.populating or _plugin_list_sorting(self.value):
            return
        self.populating = True
        try:
            if isinstance(self.owner, dict):
                members = {key: _custom_plugin_arg(self.view[key], converted, previous) for key in self.view}
                self.value.clear()
                self.value.update(members)
            else:
                self.value[:] = [_custom_plugin_arg(item, converted, previous) for item in self.view]
                self.previous_bindings = list.copy(self.owner)
            self.previous = self.value.copy()
        finally:
            self.populating = False

    def write_back(self, restore):
        if self.populating or self.previous is None or _plugin_list_sorting(self.value):
            return
        owner = self.owner
        if isinstance(owner, dict):
            if (tuple(self.previous) != tuple(self.value)
                    or any(self.previous[key] is not value for key, value in self.value.items())):
                members = {
                    key: (dict.__getitem__(owner, key) if key in self.previous and self.previous[key] is value
                          else restore(value))
                    for key, value in self.value.items()
                }
                dict.clear(owner)
                dict.update(owner, members)
        elif len(self.previous) != len(self.value) or any(a is not b for a, b in zip(self.previous, self.value)):
            bindings = {}
            for value, stored in zip(reversed(self.previous), reversed(self.previous_bindings)):
                bindings.setdefault(id(value), []).append(stored)
            members = []
            for value in self.value:
                retained = bindings.get(id(value))
                members.append(retained.pop() if retained else restore(value))
            list.__setitem__(owner, slice(None), members)


def _restore_plugin_argument(value, sources, restored, *, copies=None, previous=None):
    if id(value) in sources:
        return sources[id(value)]
    if copies is not None and id(value) not in copies:
        return value
    if id(value) in restored:
        return restored[id(value)][1]
    prior = previous.get(id(value)) if previous is not None else None
    if type(value) is dict:
        result = value
        if copies is not None:
            result = prior[1] if prior is not None else {}
        restored[id(value)] = value, result
        if result is not value:
            result.clear()
        for key, item in dict.items(value):
            result[key] = _restore_plugin_argument(item, sources, restored, copies=copies, previous=previous)
        return result
    elif type(value) is list:
        result = value
        if copies is not None:
            result = prior[1] if prior is not None else []
        restored[id(value)] = value, result
        result[:] = [_restore_plugin_argument(item, sources, restored, copies=copies, previous=previous)
                     for item in value]
        return result
    elif type(value) is tuple:
        items = tuple(_restore_plugin_argument(item, sources, restored, copies=copies, previous=previous)
                      for item in value)
        reference = prior[1] if prior is not None else value
        if all(item is original for item, original in zip(items, reference)):
            items = reference
        return restored.setdefault(id(value), (value, items))[1]
    return value


def _plugin_argument_sources(converted):
    sources = {id(entry[1]): entry[0] for entry in converted.values()
               if (len(entry) == 3 and entry[2] is not None)
               or (len(entry) == 2 and entry[0] is not entry[1] and type(entry[0]) in (dict, list))}
    sources.update((id(entry[1]), entry[0]) for entry in converted.values()
                   if isinstance(entry[0], _LazyMappingEntries))
    return sources


def _restore_plugin_arguments(converted, restored, previous=None):
    if converted:
        entries = [entry[2] for entry in converted.values() if len(entry) == 3 and entry[2] is not None]
        sources = _plugin_argument_sources(converted)
        if sources:
            def restore(value):
                return _restore_plugin_copy(value, sources, restored, previous)

            for entry in entries:
                entry.write_back(restore)
            for entry in converted.values():
                if len(entry) == 2:
                    original, builtin = entry
                    if _plugin_list_sorting(builtin):
                        continue
                    if type(original) is dict and original is not builtin:
                        original.clear()
                        original.update((key, restore(item)) for key, item in builtin.items())
                    elif type(original) is list and original is not builtin:
                        original[:] = [restore(item) for item in builtin]
                    else:
                        _restore_plugin_argument(builtin, sources, restored)


def _plugin_container_copies(result, needs_conversion, previous=None, *, isolate=False):
    # Find the containers that reach a value to convert, including cycles.
    parents = {}
    visited = set()
    pending = [result]
    affected = []
    mutable = set()
    while pending:
        value = pending.pop()
        identity = id(value)
        if identity in visited:
            continue
        visited.add(identity)
        if needs_conversion(value):
            affected.append(identity)
        if isolate and type(value) in (dict, list):
            mutable.add(identity)
        if type(value) not in (dict, list, tuple):
            continue
        for item in value.values() if type(value) is dict else value:
            if type(item) in (dict, list, tuple) or needs_conversion(item):
                parents.setdefault(id(item), set()).add(identity)
                pending.append(item)
    if isolate and affected:
        return mutable
    copies = set() if previous is None else {identity for identity in affected if identity in previous}
    while affected:
        for parent in parents.get(affected.pop(), ()):
            if parent not in copies:
                copies.add(parent)
                affected.append(parent)
    return copies


def _restore_plugin_copy(value, sources, restored, previous=None):
    copies = _plugin_container_copies(
        value, lambda member: id(member) in sources or previous is not None and id(member) in previous, previous)
    return _restore_plugin_argument(value, sources, restored, copies=copies, previous=previous)


def _restore_plugin_result(result, converted, restored, previous=None):
    if converted:
        sources = _plugin_argument_sources(converted)
        if sources:
            if restored is None:
                restored = {}
            result = _restore_plugin_copy(result, sources, restored, previous)
            if previous is not None:
                previous.update(restored)
    return result


def _refresh_plugin_arguments(converted, restored=None):
    # Reuse the containers held by suspended Python code, but read their new
    # contents and bindings from the snapshots after Jinja has run.
    temporary = set()
    if converted and (restored or any(len(entry) == 3 and entry[2] is not None for entry in converted.values())):
        previous = dict(converted)
        if restored:
            for builtin, value in restored.values():
                if builtin is not value and type(value) in (dict, list) and id(value) not in previous:
                    previous[id(value)] = value, builtin
                    temporary.add(id(value))
        converted.clear()
        # Reading a lazy member can enter Jinja before its containing
        # argument is fully normalized. Keep its unfinished copy intact.
        converted.update((key, entry) for key, entry in previous.items()
                         if len(entry) == 3 and entry[2] is None)
        for entry in previous.values():
            _custom_plugin_arg(entry[0], converted, previous)
    return temporary


def _needs_plugin_container(value):
    return (isinstance(value, (_RawSnapshotMapping, _RawSnapshotList, _LazyMappingEntries))
            or isinstance(value, (_LazyTplDict, _LazyTplList)) and value._lookup_member)


def _custom_plugin_arg(value, converted, previous=None, copies=None):
    if id(value) in converted:
        return converted[id(value)][1]
    prior = previous.get(id(value)) if previous is not None else None
    if isinstance(value, _LazyMappingEntries):
        entries = value._materialize()
        normalized = prior[1] if prior is not None else []
        converted[id(value)] = value, normalized
        converted[id(entries)] = entries, normalized
        if not _plugin_list_sorting(normalized):
            normalized[:] = [_custom_plugin_arg(member, converted, previous, copies) for member in entries]
        return normalized
    if _needs_plugin_container(value):
        entry = prior[2] if prior is not None else _PluginInventoryArgument(value)
        converted[id(value)] = value, entry.value, entry
        entry.populate(converted, previous)
        return entry.value
    # Hostvars wrappers normalize members when the plugin reads them.
    if type(value) not in (dict, list, tuple):
        return value
    if copies is None:
        copies = _plugin_container_copies(value, _needs_plugin_container)
    if type(value) is tuple:
        items = tuple(_custom_plugin_arg(item, converted, previous, copies) for item in value)
        if all(item is original for item, original in zip(items, value)):
            items = value
        # A mutable member can lead back to this tuple during conversion.
        return converted.setdefault(id(value), (value, items))[1]
    if prior is not None and prior[1] is not value:
        normalized = prior[1]
    else:
        normalized = type(value)() if id(value) in copies else value
    if _plugin_list_sorting(normalized):
        converted[id(value)] = value, normalized
        return normalized
    converted[id(value)] = (value, normalized, None) if normalized is not value else (value, value)
    if type(value) is dict:
        if normalized is not value:
            normalized.clear()
        for key, item in value.items():
            normalized[key] = _custom_plugin_arg(item, converted, previous, copies)
    else:
        normalized[:] = [_custom_plugin_arg(item, converted, previous, copies) for item in value]
    converted[id(value)] = value, normalized
    return normalized


def _wrap_custom_plugin(fn, templater):
    @wraps(fn)
    def wrapped(*args, **kwargs):
        converted = {}
        with templater._plugin_arg_scope(converted) as restored:
            copies = _plugin_container_copies((args, kwargs), _needs_plugin_container, isolate=True)
            args = tuple(_custom_plugin_arg(value, converted, copies=copies) for value in args)
            kwargs = {key: _custom_plugin_arg(value, converted, copies=copies) for key, value in kwargs.items()}
            result = fn(*args, **kwargs)
        if isinstance(result, Generator):
            return _resume_scoped_generator(result, templater, converted)
        return _restore_plugin_result(result, converted, restored)
    return wrapped


def _release_unobserved_plugin_results(restored):
    """Keep identity pairs only when a caller can still refer to the restored value."""
    import gc

    # Built-in lists and dictionaries cannot be weakly referenced. On CPython
    # count references outside this memo, including cycles among restored rows.
    if not restored or sys.implementation.name != "cpython":
        return
    gil_enabled = getattr(sys, "_is_gil_enabled", None)
    if gil_enabled is not None and not gil_enabled():
        return
    owned = {id(pair[1]): 0 for pair in restored.values()}
    edges = {}
    for builtin, value in restored.values():
        identity = id(value)
        owned[identity] += 1
        if id(builtin) in owned:
            owned[id(builtin)] += 1
        if identity not in edges:
            children = tuple(id(child) for child in gc.get_referents(value) if id(child) in owned)
            edges[identity] = children
            for child in children:
                owned[child] += 1
    del builtin, value
    pending = [id(pair[1]) for pair in restored.values() if sys.getrefcount(pair[1]) > owned[id(pair[1])] + 1]
    live = set()
    while pending:
        identity = pending.pop()
        if identity not in live:
            live.add(identity)
            pending.extend(edges[identity])
    for key in tuple(restored):
        if id(restored[key][1]) not in live:
            del restored[key]


class _ScopedGenerator(Generator):
    """Restore the caller's normalization scope while a generator is suspended."""

    def __init__(self, generator, templater, converted):
        self._generator = generator
        self._templater = templater
        self._converted = converted
        self._restored = {}

    def send(self, value):
        _release_unobserved_plugin_results(self._restored)
        with self._templater._plugin_arg_scope(self._converted, self._restored) as restored:
            result = self._generator.send(value)
        return _restore_plugin_result(result, self._converted, restored, self._restored)

    def throw(self, *args):
        _release_unobserved_plugin_results(self._restored)
        with self._templater._plugin_arg_scope(self._converted, self._restored) as restored:
            result = self._generator.throw(*args)
        return _restore_plugin_result(result, self._converted, restored, self._restored)

    def close(self):
        _release_unobserved_plugin_results(self._restored)
        with self._templater._plugin_arg_scope(self._converted, self._restored):
            return self._generator.close()


def _resume_scoped_generator(generator, templater, converted):
    return (yield from _ScopedGenerator(generator, templater, converted))


def _wrap_filter(fn):
    """Filter errors are captured, not raised (they surface when used)."""
    def wrapped(*a, **k):
        try:
            return fn(*a, **k)
        except _SetupLookupError:
            raise
        except Exception as e:
            return _captured_jinja_error(e)
    return wrapped


def _undefined_hint(hint, obj, name):
    if hint is None and obj is not jinja2.utils.missing:
        # Name the builtin type, never an internal wrapper class.
        type_name = _type_name(obj)
        if _core_at_least(2, 19):
            hint = "object of type %r has no attribute %r" % (type_name, name)
        elif isinstance(name, str):
            hint = "'%s object' has no attribute %r" % (type_name, name)
        else:
            hint = "%s object has no element %r" % (type_name, name)
    return hint


class _AnsirollUndefined(jinja2.ChainableUndefined):
    """Ansible's undefined: attribute/item access chains (keeping the first
    failure), but using the value -- str(), iteration, truth, comparison,
    `x in undefined` -- raises, like StrictUndefined (AnsibleUndefined)."""

    __str__ = __iter__ = __len__ = __eq__ = __ne__ = __bool__ = __hash__ = \
        jinja2.Undefined._fail_with_undefined_error
    __nonzero__ = __bool__

    def __init__(self, hint=None, obj=jinja2.utils.missing, name=None,
                 exc=jinja2.exceptions.UndefinedError):
        jinja2.ChainableUndefined.__init__(self, _undefined_hint(hint, obj, name), obj, name, exc)

    def __html__(self):
        self._fail_with_undefined_error()

    def __contains__(self, item):
        self._fail_with_undefined_error()

    def __repr__(self):
        if _core_at_least(2, 10) and not _core_at_least(2, 13):
            return "AnsibleUndefined"
        return jinja2.Undefined.__repr__(self)


class _StrictAnsirollUndefined(jinja2.StrictUndefined):
    # Keep nested default filters working while rejecting undefined output.
    __getattr__ = _AnsirollUndefined.__getattr__
    __getitem__ = _AnsirollUndefined.__getitem__
    __repr__ = _AnsirollUndefined.__repr__

    def __init__(self, hint=None, obj=jinja2.utils.missing, name=None,
                 exc=jinja2.exceptions.UndefinedError):
        jinja2.StrictUndefined.__init__(self, _undefined_hint(hint, obj, name), obj, name, exc)


class _ConditionalName:
    def __init__(self, context, key):
        self.context = context
        self.key = key


class _AnsirollCodeGenerator(jinja2.compiler.CodeGenerator):
    def write_commons(self):
        super().write_commons()
        if getattr(self.environment, "concat", None) is _concat_keyword_segments:
            # Bundled Jinja refers to its global concatenator in buffers.
            self.writeline("concat = environment.concat")

    def func(self, name):
        # A Python plugin can call back into any generated template body,
        # including recursive loops and blocks, without a new render_string.
        if hasattr(self.environment, "_ansiroll_templater"):
            self.writeline("@environment._ansiroll_templater._wrap_jinja_callback")
        return super().func(name)


class _ConditionalCodeGenerator(_AnsirollCodeGenerator):
    """Observe external names at their use sites in conditional templates."""

    def get_resolve_func(self):
        return self.get_context_ref() + "._defer_name"

    def visit_Name(self, node, frame):
        if node.ctx == "load":
            self.write("context._consume_name(")
        super().visit_Name(node, frame)
        if node.ctx == "load":
            self.write(")")


class _FileCodeGenerator(_AnsirollCodeGenerator):
    def write_commons(self):
        super().write_commons()
        # Jinja 2.11 uses its string-only global concat unless we bind the
        # file environment's concatenator in the root and block functions.
        self.writeline("concat = environment.concat")

    def _output_child_to_const(self, node, frame, finalize):
        if not isinstance(node, jinja2.nodes.TemplateData):
            raise jinja2.nodes.Impossible()
        return super()._output_child_to_const(node, frame, finalize)

    def _output_child_pre(self, node, frame, finalize):
        if finalize.src is not None:
            self.write(finalize.src)

    def _output_child_post(self, node, frame, finalize):
        if finalize.src is not None:
            self.write(")")

    def visit_Concat(self, node, frame):
        self.write("environment._ansiroll_concat_expression(" + self.get_context_ref() + ".eval_ctx, (")
        for operand in node.nodes:
            self.visit(operand, frame)
            self.write(", ")
        self.write("))")


class _ConditionalFileCodeGenerator(_ConditionalCodeGenerator, _FileCodeGenerator):
    pass


def _concat_file_output(nodes):
    preserve_none = not _core_at_least(2, 19, 1)
    values = [value for value in nodes if preserve_none or value is not None]
    if len(values) < 2:
        return values[0] if values else None
    return "".join(map(str, _native_output_value(values)))


def _concat_legacy_setup_native(nodes):
    values = [_fail_on_undef(value) for value in nodes]
    if not values:
        return None
    result = values[0] if len(values) == 1 else _join_legacy_setup_text(values)
    return _finalize_legacy_native_text(result, "")


class _SetupJsonLiterals(ast.NodeTransformer):
    values = {"true": "True", "false": "False", "null": "None"}

    def visit_Name(self, node):
        literal = self.values.get(node.id)
        return ast.parse(literal, mode="eval").body if literal is not None else node


def _convert_legacy_setup_text(text):
    if isinstance(text, str) and (text.startswith(("{", "[")) or text in ("True", "False")):
        try:
            return ast.literal_eval(_SetupJsonLiterals().visit(ast.parse(text, mode="eval")))
        except (TypeError, SyntaxError, ValueError, RecursionError, MemoryError):
            pass
    return text


def _concat_legacy_setup_text(nodes):
    values = [_fail_on_undef(value) for value in nodes]
    if len(values) == 1 and isinstance(values[0], _LegacyNativeText):
        return values[0]
    text = _join_legacy_setup_text(values)
    return _convert_legacy_setup_result(text) if _core_at_least(2, 13) else text


def _convert_legacy_setup_result(text):
    converted = _convert_legacy_setup_text(text)
    if converted is text:
        return text
    if isinstance(text, _UntrustedConditionValue):
        marker = _LegacyPlainLookupText if isinstance(text, _LegacyPlainLookupText) else True
        return _mark_unsafe(converted, condition_text=marker)
    return converted


def _join_legacy_setup_text(values):
    text = "".join(map(str, values))
    if any(isinstance(value, _UntrustedConditionValue) and not isinstance(value, _LegacyPlainLookupText)
           for value in values):
        return _UntrustedConditionValue(text)
    if any(isinstance(value, _LegacyPlainLookupText) for value in values):
        return _LegacyPlainLookupText(text)
    return text


def _concat_legacy_setup_expression(eval_ctx, values):
    join = jinja2.runtime.markup_join if eval_ctx.autoescape else jinja2.runtime.str_join
    return join(values)


def _native_file_text(value):
    if value is None:
        return ""
    return str(_native_output_value(value, plain_strings=True))


def _file_string_filter(value):
    return _string_filter(_finalize_file_value(value, preserve_omit=True))


def _concat_file_expression(eval_ctx, values):
    join = jinja2.runtime.markup_join if eval_ctx.autoescape else jinja2.runtime.str_join
    return join(_finalize_file_value(value, preserve_omit=True) for value in values)


def _finalize_file_value(value, *, preserve_omit=False):
    if isinstance(value, dict):
        out = {}
        for key, member in value.items():
            if preserve_omit or not isinstance(member, _Omit):
                key = _KEYWORD_OMIT if preserve_omit and isinstance(key, _Omit) else _fail_on_undef(key)
                out[key] = _finalize_file_value(member, preserve_omit=preserve_omit)
        return out
    if isinstance(value, (list, tuple)):
        members = [_finalize_file_value(member, preserve_omit=preserve_omit) for member in value
                   if preserve_omit or not isinstance(member, _Omit)]
        return tuple(members) if preserve_omit and isinstance(value, tuple) else members
    if preserve_omit and isinstance(value, _Omit):
        return _KEYWORD_OMIT
    return _fail_on_undef(value)


class _KeywordCodeGenerator(_AnsirollCodeGenerator, NativeCodeGenerator):
    def write_commons(self):
        super().write_commons()
        self.writeline("concat = environment._ansiroll_keyword_capture")

    def _output_child_to_const(self, node, frame, finalize):
        if not isinstance(node, jinja2.nodes.TemplateData) and not (
                frame.buffer is not None and self.environment._ansiroll_legacy_text_capture):
            raise jinja2.nodes.Impossible()
        return super()._output_child_to_const(node, frame, finalize)


class _ConditionalKeywordCodeGenerator(_ConditionalCodeGenerator, _KeywordCodeGenerator):
    pass


class _AnsirollContext(jinja2.runtime.Context):
    """Template variables are templated lazily when a template looks them up.

    Like Ansible's AnsibleJ2Vars (<= 2.18) and lazy templating (2.19+), a
    trusted variable value that is itself a template renders on access; data
    marked as never-templated (results, facts, rendered output) is returned
    verbatim.  Names bound inside the template itself are never touched."""

    def _defer_name(self, key):
        scope = self.parent.get("vars")
        if key in self or (isinstance(scope, _HandlerNameVars) and key in scope):
            return _ConditionalName(self, key)
        return jinja2.runtime.missing

    @staticmethod
    def _consume_name(value):
        while isinstance(value, _ConditionalName):
            value = value.context.resolve_or_missing(value.key)
        return value

    def resolve_or_missing(self, key):
        if key in self.vars:
            return self.vars[key]
        scope = self.parent.get("vars")
        if isinstance(scope, _HandlerNameVars) and key in scope:
            return scope[key]
        if key not in self.parent:
            return jinja2.runtime.missing
        value = self.parent[key]
        if isinstance(value, _PlayVarTemplate) and isinstance(scope, _PlayVarView):
            value = scope.scope[key]
        else:
            templater = getattr(self.environment, "_ansiroll_templater", None)
            if templater is not None and not str(key).startswith("__ansiroll"):
                context = scope.scope if isinstance(scope, _PlayVarView) else self.parent
                value = templater.resolve_variable(
                    key, value, context, strict=self.environment.undefined is _StrictAnsirollUndefined)
        return _keyword_omit_value(value, self.parent)


class _KeywordContext(_AnsirollContext):
    def call(__self, __obj, *args, **kwargs):
        return _keyword_omit_value(super().call(__obj, *args, **kwargs), __self.parent)


class _PluginDict(dict):
    """env.filters/env.tests replacement that reports plugins which exist but
    failed to load, with Ansible's error message."""

    def __init__(self, kind, errors):
        super().__init__()
        self._kind = kind
        self._errors = errors  # name -> load error text

    def _check(self, name):
        if not dict.__contains__(self, name) and name in self._errors:
            raise jinja2.TemplateError("%s plugin '%s' failed to load: %s"
                                       % (self._kind, name, self._errors[name]))

    def __contains__(self, name):
        self._check(name)
        return dict.__contains__(self, name)

    def get(self, name, default=None):
        self._check(name)
        return dict.get(self, name, default)

    def __getitem__(self, name):
        self._check(name)
        return dict.__getitem__(self, name)


_LEGACY_STRING_FILTERS = ("string", "to_json", "to_nice_json", "to_yaml", "to_nice_yaml", "ppretty", "json")


class _LegacyNativeFilters(ChainMap):
    def __init__(self, filters, string_filters):
        super().__init__(filters)
        self._string_filters = string_filters

    def __getitem__(self, name):
        fn = self.maps[0][name]
        if name not in self._string_filters:
            return fn

        @wraps(fn)
        def preserve_text(*args, **kwargs):
            result = fn(*args, **kwargs)
            if isinstance(result, _Omit) or _is_undef(result):
                return result
            unsafe = isinstance(result, _NO_TEMPLATE) or any(
                isinstance(arg, _NO_TEMPLATE) for arg in (*args, *kwargs.values()))
            return (_LegacyNativeUnsafeText if unsafe else _LegacyNativeText)(result)

        return preserve_text


def _captured_jinja_error(error, syntax=False):
    """Return an Ansible-shaped lazy error for a Jinja compile/render failure."""
    message = str(error)
    missing = re.match(r"no (filter|test) named (.+)", message, re.I)
    if missing:
        message = "No %s named %s" % (
            missing.group(1).lower(), missing.group(2)
        )
    elif syntax:
        message = "Syntax error in template: %s" % message
    missing = isinstance(error, jinja2.UndefinedError) and not isinstance(error, _CapturedTemplateError)
    return _captured(message, missing=missing)


def _bare_template_expression(text, *, lex=None, verify=False):
    stripped = text.strip()
    if not (stripped.startswith("{{") and stripped.endswith("}}")):
        return None
    inner = stripped[2:-2]
    if not (verify or "{{" in inner or "}}" in inner or "{%" in inner or inner.startswith(("-", "+"))
            or inner.endswith(("-", "}"))):
        return inner.strip()
    try:
        tokens = iter((lex or jinja2.Environment().lex)(stripped))
        _, kind, opening = next(tokens, (None, None, None))
        if kind != "variable_begin":
            return None
        for _, kind, closing in tokens:
            if kind == "variable_end":
                if next(tokens, None) is None:
                    return stripped[len(opening):-len(closing)].strip()
                break
    except jinja2.TemplateSyntaxError:
        # Rendering reports the error when the variable is consumed.
        pass
    return None


class _AnsirollTemplate(jinja2.Template):
    def new_context(self, vars=None, shared=False, locals=None):
        # Ansible through 2.14 can bind a typed loop index. Jinja's
        # default context constructor unpacks the mapping as keywords.
        if (not shared and vars and not _core_at_least(2, 15)
                and any(not isinstance(key, str) for key in vars)):
            vars = {**self.globals, **vars}
            shared = True
        return super().new_context(vars, shared, locals)


class _Templater:
    """Thin wrapper over the Jinja2 runtime."""

    _LOOKUP_CALL = re.compile(r"\b(?:lookup|query|q)\b\s*(?:\)\s*)*\(")
    _SCOPE_REFERENCE = re.compile(r"\b(?:hostvars|vars)\b")

    def __init__(self):
        self._expr_cache = {}
        self._legacy_native_expression_environments = {}
        self._condition_list_cache = {}
        self._template_cache = {}
        self._file_environments = {}
        self._resolving_delegated_file_value = False
        self._keyword_environments = {}
        self._lookup_templates = {}
        self._inherited_lookup_scans = {}
        self._current_ctx = {}
        self._untrusted_task_interpolation = None
        self._native_inline_unsafe = None
        self._legacy_setup_lookup_text = None
        self._custom_plugin_args = None
        self._plugin_errors = {"filter": {}, "test": {}}
        self._baked_plugin_names = {"filter": set(), "test": set()}
        self._lookup_sources = {}   # name -> python source (loaded on demand)
        self._lookup_loaded = {}    # name -> run(terms, variables) callable
        self._lookup_errors = {}    # name -> load error text
        self.env = jinja2.Environment(
            undefined=_AnsirollUndefined,
            keep_trailing_newline=True,
            finalize=(getattr(jinja2, "pass_context", None) or jinja2.contextfunction)(_finalize_text_segment),
        )
        self.env.context_class = _AnsirollContext
        self.env.code_generator_class = _AnsirollCodeGenerator
        self.env.template_class = _AnsirollTemplate
        self.env._ansiroll_templater = self
        self._resolving = []        # variable templates being rendered (cycles)
        self._runtime = None        # bound by Runtime for lazy containers
        filters = _PluginDict("filter", self._plugin_errors["filter"])
        filters.update(self.env.filters)
        self.env.filters = filters
        eval_context_filter = getattr(jinja2, "pass_eval_context", None) or jinja2.evalcontextfilter
        self.env.filters["tojson"] = eval_context_filter(_jinja_tojson)
        if _core_at_least(2, 19):
            self.env.filters["string"] = _string_filter
            self.env.filters["ansible.builtin.string"] = _string_filter
            pprint_filter = self.env.filters["pprint"]
            self.env.filters["pprint"] = _wrap_filter(
                lambda value: pprint_filter(_fail_on_undef(_mark_unsafe(_concretize(value)))))
        tests = _PluginDict("test", self._plugin_errors["test"])
        tests.update((name, _preserve_setup_lookup_marker(fn)) for name, fn in self.env.tests.items())
        self.env.tests = tests
        for name in ("d", "default"):
            self.env.filters[name] = _preserve_captured_errors(self.env.filters[name])
        for name in ("defined", "undefined"):
            self.env.tests[name] = _preserve_captured_errors(self.env.tests[name])
        # A few commonly-used Ansible filters/tests, best-effort.
        for fname, func in _ANSIBLE_FILTERS.items():
            self.env.filters.setdefault(fname, _wrap_filter(func))
        if _core_at_least(2, 14):
            self.env.filters["ansible.legacy.comment"] = self.env.filters["ansible.builtin.comment"]
        for tname, tfunc in _ANSIBLE_TESTS.items():
            self.env.tests.setdefault(tname, _preserve_setup_lookup_marker(tfunc))
        self.env.filters["ansible._protomatter.dump_object"] = _dump_object
        # Bind the render context so context-dependent lookups ('vars') work.
        self.env.globals.setdefault("lookup", self._g_lookup)
        self.env.globals.setdefault("query", self._g_query)
        self.env.globals.setdefault("q", self._g_query)
        self.env.globals.setdefault("now", _jinja_now)
        self.env.globals.setdefault("undef", _jinja_undef)
        self.env.globals["dict"] = _jinja_dict
        self._strict_env = self.env.overlay(undefined=_StrictAnsirollUndefined)
        self._conditional_env = self.env.overlay()
        self._conditional_env.code_generator_class = _ConditionalCodeGenerator
        self._strict_conditional_env = self._conditional_env.overlay(undefined=_StrictAnsirollUndefined)

    @contextmanager
    def _plugin_arg_scope(self, converted, previous_results=None):
        previous = self._custom_plugin_args
        if converted is previous:
            yield None
            return
        restored = {} if converted is not None else None
        suspended = {}
        _restore_plugin_arguments(previous, suspended)
        self._custom_plugin_args = converted
        temporary = set()
        try:
            temporary = _refresh_plugin_arguments(converted, previous_results)
            yield restored
        finally:
            try:
                _restore_plugin_arguments(converted, restored, previous_results)
            finally:
                for key in temporary:
                    converted.pop(key, None)
                self._custom_plugin_args = previous
                _refresh_plugin_arguments(previous, suspended)

    def _wrap_jinja_callback(self, body):
        @wraps(body)
        def wrapped(*args, **kwargs):
            if self._custom_plugin_args is None:
                result = body(*args, **kwargs)
            else:
                with self._plugin_arg_scope(None):
                    result = body(*args, **kwargs)
            # Jinja can create the generator before a plugin enters its scope,
            # then advance it from that plugin (for example loop.nextitem).
            if isinstance(result, Generator):
                return _resume_scoped_generator(result, self, None)
            return result
        return wrapped

    def _lookup_ctx(self, name, terms, kwargs):
        """The vars lookup templates trusted values like a variable reference."""
        ctx = self._current_ctx
        qualified_name = str(name)
        legacy_setup = _LEGACY_SETUP_TEMPLATE in ctx
        mode = _setup_lookup_error_mode(kwargs.get("errors"))
        override = self._setup_lookup_override(name)
        if override is not None:
            if override not in self._lookup_sources and override not in self._lookup_loaded:
                raise _SetupLookupError("setup requires a bundled controller lookup %r" % name)
            raise _UnsupportedLookup(name)
        if legacy_setup and not _legacy_setup_supports_lookup(qualified_name):
            if qualified_name in self._lookup_sources:
                raise _UnsupportedLookup(qualified_name)
            return ctx
        if qualified_name.rsplit(".", 1)[-1] != "vars" or not isinstance(ctx, dict):
            return ctx
        view = dict(ctx)
        has_default = kwargs.get("default") is not None
        for term in terms:
            key = str(term)
            if key not in ctx:
                if legacy_setup and not has_default:
                    break
                continue
            if key.startswith("__ansiroll"):
                continue
            try:
                value = _keyword_omit_value(self.resolve_variable(key, ctx[key], ctx), ctx)
                if legacy_setup:
                    resolve_setup_vars = False
                    if key == "vars" and isinstance(value, _PlayVarView):
                        # Direct magic vars reads expose source text. The vars
                        # lookup resolves its selected variable before returning it.
                        value = _PlayVarView(dict.copy(value), value.scope, value._loop_snapshot,
                                             resolve_setup_vars=True)
                        # Resolve inside this handler when lookup errors can
                        # change the result to None or an empty query list.
                        resolve_setup_vars = mode != "strict"
                    value = _mark_unsafe(value, fail_on_undefined=True, resolve_setup_vars=resolve_setup_vars)
            except _SetupFileLookupError as error:
                if not legacy_setup or mode == "strict":
                    raise
                if mode == "warn":
                    _warn_setup_template(ctx, "lookup plugin %r failed: %s" % (name, error))
                return None
            except _CapturedTemplateError:
                raise
            except jinja2.UndefinedError:
                if not legacy_setup:
                    raise
                view.pop(key, None)
                if not has_default:
                    break
                continue
            view[key] = _LookupHostVars(value) if key == "hostvars" and isinstance(value, _LazyTplDict) else value
        return view

    def _setup_lookup_override(self, name):
        setup_lookups = self._current_ctx.get("__ansiroll_setup_controller_lookups") or {}
        return "file" if name in setup_lookups.get("file_overrides", ()) else None

    def _keyword_member(self, access, container, key):
        return _keyword_omit_value(access(container, key), self._current_ctx)

    def _mark_lookup_result(self, value, kwargs):
        if _is_undef(value):
            return value
        # Expose the requested legacy type without granting lookup text trust.
        condition_text = _LEGACY_SETUP_TEMPLATE in self._current_ctx
        if _legacy_setup_plain_lookup(self._current_ctx, kwargs):
            condition_text = _LegacyPlainLookupText
        if condition_text and value is not None and (not isinstance(value, (list, tuple)) or value):
            marker = _LegacyPlainLookupText if condition_text is _LegacyPlainLookupText else _UntrustedConditionValue
            self._note_legacy_setup_lookup_text(marker)
        return _mark_unsafe(value, preserve_lookup_hostvars=True, condition_text=condition_text)

    def _note_legacy_setup_lookup_text(self, marker):
        current = self._legacy_setup_lookup_text
        if current is not None and (not current or marker is _UntrustedConditionValue):
            self._legacy_setup_lookup_text = marker

    def _g_lookup(self, name, *a, **k):
        try:
            a = tuple(self._template_lookup_term(v) for v in a)
            k = {key: self._template_lookup_arg(value) for key, value in k.items()}
            ctx = self._lookup_ctx(name, a, k)
            if ctx is None:
                return [] if k.get("wantlist", False) else None
            # Lookup output is data and is never templated again.
            return self._mark_lookup_result(_lookup(name, *a, _ansiroll_ctx=ctx, **k), k)
        except _FileLookupOptionError as error:
            return self._file_lookup_option_failure(name, error, k.get("errors"), k.get("wantlist", False))
        except _UnsupportedLookup:
            override = self._setup_lookup_override(name)
            vals = self._plugin_lookup(override or name, a, k, setup_alias=name if override else None)
            if _is_undef(vals):
                return vals
            return self._mark_lookup_result(_lookup_result(vals, self._current_ctx, k, k.get("wantlist", False)), k)
        except _SetupLookupError:
            raise
        except jinja2.UndefinedError as e:
            return _captured_jinja_error(e)
        except Exception as e:
            return _captured(str(e))

    def _g_query(self, name, *a, **k):
        try:
            a = tuple(self._template_lookup_term(v) for v in a)
            k = {key: self._template_lookup_arg(value) for key, value in k.items()}
            ctx = self._lookup_ctx(name, a, k)
            if ctx is None:
                return []
            return self._mark_lookup_result(_query(name, *a, _ansiroll_ctx=ctx, **k), k)
        except _FileLookupOptionError as error:
            return self._file_lookup_option_failure(name, error, k.get("errors"), True)
        except _UnsupportedLookup:
            override = self._setup_lookup_override(name)
            vals = self._plugin_lookup(override or name, a, k, setup_alias=name if override else None)
            if vals is None:
                return []
            return vals if _is_undef(vals) else self._mark_lookup_result(vals, k)
        except _SetupLookupError:
            raise
        except jinja2.UndefinedError as e:
            return _captured_jinja_error(e)
        except Exception as e:
            return _captured(str(e))

    def _file_lookup_option_failure(self, name, error, mode, wantlist):
        if mode not in ("warn", "ignore"):
            return _captured(str(error))
        if mode == "warn":
            message = "An unhandled exception occurred while running the lookup plugin '%s': %s" % (name, error)
            if self._runtime is None:
                sys.stderr.write("[WARNING]: %s\n" % message)
            else:
                self._runtime.on_warning(message)
        return [] if wantlist else None

    def _template_lookup_term(self, value):
        rendered = self._template_lookup_arg(value)
        if _is_undef(rendered):
            rendered._fail_with_undefined_error()
        return rendered

    def _template_lookup_arg(self, value):
        """Render lookup arguments, preserving missing values and raising evaluation failures."""
        if isinstance(value, (dict, _RawSnapshotMapping)):
            return {self._template_lookup_arg(k): self._template_lookup_arg(v)
                    for k, v in value.items()}
        if isinstance(value, (list, _LazyMappingEntries, _RawSnapshotList)):
            return [self._template_lookup_arg(v) for v in value]
        if isinstance(value, tuple):
            return tuple(self._template_lookup_arg(v) for v in value)
        if isinstance(value, str):
            value = self.render_string(value, self._current_ctx)
            if isinstance(value, (dict, list, tuple, _LazyMappingEntries, _RawSnapshotMapping, _RawSnapshotList)):
                return self._template_lookup_arg(value)
        _raise_captured_template_error(value)
        return value

    def register_plugins(self, plugins):
        """Load baked role/playbook-adjacent Jinja plugin sources."""
        for p in (plugins or []):
            kind, name, source = p.get("kind"), p.get("name"), p.get("source")
            if kind == "lookup":
                self._lookup_sources.setdefault(name, source)
                continue
            attr, target = (("filters", self.env.filters) if kind == "filter"
                            else ("tests", self.env.tests))
            try:
                ns = {"__name__": "ansiroll_%s_%s" % (kind, name)}
                exec(compile(source, "<%s_plugins/%s.py>" % (kind, name), "exec"), ns)
                module_cls = ns.get("FilterModule" if kind == "filter" else "TestModule")
                if module_cls is None:
                    continue
                provided = getattr(module_cls(), attr)()
            except Exception:
                continue  # a whole-file failure cannot be attributed to a name
            for pname, fn in provided.items():
                try:
                    # Mirror Ansible's registration-time plugin inspection: a
                    # plugin whose wrapper raises here "fails to load".
                    accept_args_markers = bool(getattr(fn, "accept_args_markers", False))
                except Exception as e:
                    self._plugin_errors[kind][pname] = str(e)
                    continue
                wrapped = _wrap_custom_plugin(fn, self)
                if kind == "filter":
                    wrapped = _wrap_filter(wrapped)
                if not accept_args_markers:
                    wrapped = _preserve_setup_lookup_marker(wrapped)
                target[pname] = wrapped
                if "." not in pname:
                    self._baked_plugin_names[kind].add(pname)

    def _plugin_lookup(self, name, args, kwargs, *, setup_alias=None):
        """Run a baked lookup plugin; errors come back captured."""
        if name in self._lookup_loaded:
            try:
                variables = _LookupVars(self._current_ctx or {}, self)
                converted = {}
                with self._plugin_arg_scope(converted) as restored:
                    terms = _custom_plugin_arg(list(args), converted)
                    control_options = {"errors", "wantlist"}
                    if _legacy_templating():
                        control_options.add("allow_unsafe")
                    plugin_options = {key: value for key, value in kwargs.items() if key not in control_options}
                    options = _custom_plugin_arg(plugin_options, converted)
                    result = list(self._lookup_loaded[name](terms, variables, **options))
                return _restore_plugin_result(result, converted, restored)
            except _SetupLookupError:
                raise
            except Exception as e:
                strict_error = _SetupLookupError
                if setup_alias is not None:
                    if _core_at_least(2, 19):
                        if _setup_lookup_error_mode(kwargs.get("errors")) == "strict":
                            return _SetupLookupMarker("lookup plugin %r failed: %s" % (setup_alias, e))
                        return _setup_lookup_error(self._current_ctx, setup_alias, kwargs, str(e))
                    if not isinstance(e, _FileLookupOptionError):
                        strict_error = _SetupFileLookupError
                if _recover_legacy_lookup_error(self._current_ctx, name, kwargs, e, strict_error=strict_error):
                    return None
                return _captured("lookup plugin '%s' failed: %s" % (name, e))
        if name in self._lookup_errors:
            return _captured("lookup plugin '%s' failed to load: %s"
                             % (name, self._lookup_errors[name]))
        source = self._lookup_sources.get(name)
        if source is None:
            return _captured("lookup plugin '%s' was not found" % name)
        try:
            ns = {"__name__": "ansiroll_lookup_%s" % name}
            exec(compile(source, "<lookup_plugins/%s.py>" % name, "exec"), ns)
            module_cls = ns["LookupModule"]
            inst = module_cls()

            def run(terms, variables, **kw):
                return inst.run(terms, variables=variables, **kw)
            self._lookup_loaded[name] = run
        except Exception as e:
            self._lookup_errors[name] = str(e)
            return _captured("lookup plugin '%s' failed to load: %s" % (name, e))
        return self._plugin_lookup(name, args, kwargs, setup_alias=setup_alias)

    def resolve_variable(self, key, value, ctx, strict=False):
        """Template a variable's trusted value when a template references it."""
        if isinstance(value, _DelegatedTemplateValue):
            return value.resolve()
        if isinstance(value, _StandaloneHostVarsBinding):
            return value.resolve(self._runtime, ctx, strict=strict)
        self._observe_untrusted(value)
        looks_templated = _looks_setup_template if _LEGACY_SETUP_TEMPLATE in ctx else partial(
            _looks_templated, comments=ctx.get(_CHECK_MODE_TEMPLATE) is not None)
        if type(value) in (str, _TaskVarTemplate, _BlockVarTemplate, _PlayVarTemplate) and looks_templated(value):
            cache = None
            if isinstance(ctx, _PlayVarScope) and isinstance(value, _TaskVarTemplate):
                cache = ctx.resolved_task
            cache_key = (key, id(value))
            if cache is not None and cache_key in cache:
                return self._observe_untrusted(cache[cache_key])
            marker = (key, value)
            if marker in self._resolving:
                return _captured("Recursive loop detected in template: %s" % value)
            self._resolving.append(marker)
            try:
                result = self.render_string(value, ctx, strict=strict)
                if cache is not None:
                    cache[cache_key] = result
                return self._observe_untrusted(result)
            finally:
                self._resolving.pop()
        if isinstance(value, (_LazyTplDict, _LazyTplList)) and value._dynamic:
            resolved = _lazy_wrap(value, value._rt, ctx)
            if value._task_vars and isinstance(ctx, _PlayVarScope):
                resolved._task_binding = key
            return resolved
        if self._runtime is not None:
            if type(value) in (dict, list, _LoopVarsSnapshot, _RegisteredResult):
                return _lazy_wrap(value, self._runtime, ctx)
            if type(value) is tuple and self._untrusted_task_interpolation is not None:
                return _LazyTplTuple(value, self._runtime, ctx)
        return value

    def _observe_untrusted(self, value):
        if isinstance(value, _UntrustedConditionValue):
            if self._legacy_setup_lookup_text is not None:
                marker = _LegacyPlainLookupText if isinstance(value, _LegacyPlainLookupText) else _UntrustedConditionValue
                self._note_legacy_setup_lookup_text(marker)
            if self._untrusted_task_interpolation is not None:
                self._untrusted_task_interpolation = True
            if self._native_inline_unsafe is not None:
                self._native_inline_unsafe = True
        return value

    def render_conditional_template(self, text, ctx, strict=False):
        # A rendered alias can lose its marker when combined with literal text.
        previous = self._untrusted_task_interpolation
        self._untrusted_task_interpolation = False
        try:
            result = self.render_string(text, ctx, strict=strict)
            # Resolve lazy members while tracking is still active. Computed
            # booleans, including assertion lists, need no expression parsing.
            if isinstance(result, (list, tuple)):
                result = _mark_unsafe(result)
            if (self._untrusted_task_interpolation and isinstance(result, (str, list, tuple))
                    and _condition_contains_string(result, str)):
                raise UntrustedConditional("Encountered untrusted template or expression.")
            return result
        finally:
            self._untrusted_task_interpolation = previous

    def _play_var_scope(self, ctx, strict):
        if isinstance(ctx, _PlayVarScope):
            return ctx
        hostvars = ctx.get("hostvars")
        task_host = (dict.get(hostvars, self._runtime.host)
                     if self._runtime is not None and isinstance(hostvars, dict) else None)
        if (_LEGACY_SETUP_TEMPLATE in ctx or isinstance(task_host, _TaskHostVars) or ctx.get(_DEFER_LOOKUP_NAMES)
                or isinstance(ctx.get("vars"), _LoopVarsSnapshot)
                or any(isinstance(value, (_PlayVarTemplate, _DelegatedTemplateValue, _StandaloneHostVarsBinding))
                       or _is_deferred_block_var(value)
                       for value in ctx.values())):
            return _PlayVarScope(ctx, self, strict)
        return ctx

    def render_string(self, text, ctx, _depth=0, strict=False, *, comment_only=False,
                      file_newline=None, file_options=(), file_header=False):
        if not isinstance(text, str) or isinstance(text, _NO_TEMPLATE + (_LegacyNativeText,)):
            return text
        legacy_setup = file_newline is None and _LEGACY_SETUP_TEMPLATE in ctx
        if file_newline is None:
            comments = comment_only or ctx.get(_CHECK_MODE_TEMPLATE) is not None
            templated = (_looks_setup_template(text) if legacy_setup else
                         _looks_templated(text, comments=comments))
        else:
            settings = dict(file_options)
            starts = [
                settings.get(kind + "_start_string", getattr(self.env, kind + "_start_string"))
                for kind in ("variable", "block", "comment")
            ]
            if (any(not isinstance(start, str) or not start for start in starts)
                    or _core_at_least(2, 19) and len(set(starts)) != len(starts)):
                raise ValueError("template opening delimiters must be distinct non-empty strings")
            templated = file_header or any(start in text for start in starts)
        if not templated:
            if file_newline is not None and _legacy_templating():
                return text.replace("\r\n", "\n").replace("\r", "\n").replace("\n", file_newline)
            return text
        if legacy_setup:
            raw = _legacy_setup_literal_input(text, ctx)
            if raw is None:
                return _legacy_setup_null_value(text, ctx)
            if isinstance(raw, Number):
                return raw
        ctx = self._play_var_scope(ctx, strict)
        previous = self._current_ctx
        scope = ctx.get("vars")
        self._current_ctx = scope if isinstance(scope, _HandlerNameVars) else ctx
        previous_setup_lookup_text = self._legacy_setup_lookup_text
        if legacy_setup:
            self._legacy_setup_lookup_text = False
        previous_interpolation = self._untrusted_task_interpolation
        alias = previous_interpolation is not None and isinstance(text, (_TaskVarTemplate, _PlayVarTemplate))
        if alias:
            self._untrusted_task_interpolation = False
        try:
            # A Python plugin can read an alias that starts a nested template.
            # Its Jinja expressions still need lazy hostvars entries.
            with self._plugin_arg_scope(None):
                try:
                    result = self._render_string(
                        text, ctx, strict, file_newline=file_newline, file_options=file_options, file_header=file_header)
                except _SetupLookupUndefined as error:
                    result = _captured_jinja_error(error)
            if legacy_setup:
                config = ctx.get("__ansiroll_controller_config", {})
                if config.get("DEFAULT_UNDEFINED_VAR_BEHAVIOR") is False:
                    try:
                        _fail_on_undef(result)
                    except _CapturedTemplateError:
                        raise
                    except jinja2.UndefinedError:
                        source = text.partition("\n")[2] if text.startswith("#jinja2:") else text
                        return _UnsafeText(source)
                if result is None and _legacy_non_native(ctx):
                    return _legacy_setup_null_value(text, ctx)
                marker = self._legacy_setup_lookup_text
                if marker is _UntrustedConditionValue and isinstance(result, _LegacyNativeText):
                    result = _legacy_native_text(result, unsafe=True)
                elif marker and isinstance(result, str) and not isinstance(result, (_Omit, _LegacyNativeText)):
                    result = marker(result)
                elif marker and isinstance(result, (dict, list, tuple)):
                    result = _mark_unsafe(result, condition_text=marker, preserve_lookup_hostvars=True,
                                          preserve_native_text=marker is _LegacyPlainLookupText)
            if alias:
                if isinstance(result, (bool, dict, list, tuple)):
                    # Collection members carry their own markers, which the
                    # consuming expression observes when it reads them.
                    self._untrusted_task_interpolation = False
                elif self._untrusted_task_interpolation and isinstance(result, str):
                    # A later read of a cached alias must preserve the marker.
                    result = _UntrustedConditionValue(result)
                else:
                    self._observe_untrusted(result)
        finally:
            self._legacy_setup_lookup_text = previous_setup_lookup_text
            if alias:
                self._untrusted_task_interpolation |= previous_interpolation
            # A nested render (a lazily templated variable, a lookup term)
            # must not leave its context behind for the outer template.
            self._current_ctx = previous
        if isinstance(result, (_UntrustedConditionValue, _LegacyNativeText)):
            return result
        if isinstance(result, str):
            # Rendered output is data: like Ansible, it is never templated
            # again (trusted variable values are templated when looked up).
            looks_templated = _looks_setup_template if legacy_setup else partial(_looks_templated, comments=True)
            return (_UnsafeText(result) if looks_templated(result)
                    else str(result) if isinstance(result, _UnsafeTemplate)
                    else result)
        return _rendered_number(result, text, ctx)

    def _conditional_member(self, env, node):
        expression = None

        def evaluate(ctx):
            nonlocal expression
            if expression is None:
                nodes = jinja2.nodes
                assignment = nodes.Assign(nodes.Name("result", "store"), node, lineno=1)
                template = env.from_string(nodes.Template([assignment], lineno=1))
                expression = jinja2.environment.TemplateExpression(template, False)
            previous = self._untrusted_task_interpolation
            self._untrusted_task_interpolation = False
            try:
                value = _concretize(expression(ctx))
                if self._untrusted_task_interpolation and isinstance(value, (str, dict, list, tuple)):
                    value = self._observe_derived_value(_mark_unsafe(value, condition_text=True), ctx)
                return value
            finally:
                # A boolean's inputs don't taint the expression in a sibling.
                self._untrusted_task_interpolation = previous

        return evaluate

    def _conditional_collection(self, env, node):
        nodes = jinja2.nodes
        if isinstance(node, (nodes.List, nodes.Tuple)):
            collection = tuple if isinstance(node, nodes.Tuple) else list
            members = [self._conditional_collection(env, item) or self._conditional_member(env, item)
                       for item in node.items]
            return lambda ctx: collection(member(ctx) for member in members)
        if isinstance(node, nodes.Dict):
            pairs = [(self._conditional_member(env, pair.key),
                      self._conditional_collection(env, pair.value) or self._conditional_member(env, pair.value))
                     for pair in node.items]
            return lambda ctx: {key(ctx): value(ctx) for key, value in pairs}
        if isinstance(node, nodes.Call):
            target = node.node
            if isinstance(target, nodes.Getattr) and target.attr == "copy" and isinstance(target.node, nodes.Dict):
                if not (node.args or node.kwargs or node.dyn_args or node.dyn_kwargs):
                    return self._conditional_collection(env, target.node)
            if isinstance(target, nodes.Name) and target.name == "dict" and env.globals.get("dict") is _jinja_dict:
                return self._conditional_dict_call(env, node)
        if isinstance(node, nodes.Add):
            left = self._conditional_collection(env, node.left)
            right = self._conditional_collection(env, node.right)
            if left or right:
                left = left or self._conditional_member(env, node.left)
                right = right or self._conditional_member(env, node.right)
                return lambda ctx: left(ctx) + right(ctx)
        if isinstance(node, nodes.CondExpr) and node.expr2 is not None:
            selected = self._conditional_collection(env, node.expr1)
            alternate = self._conditional_collection(env, node.expr2)
            if selected or alternate:
                test = self._conditional_member(env, node.test)
                selected = selected or self._conditional_member(env, node.expr1)
                alternate = alternate or self._conditional_member(env, node.expr2)
                return lambda ctx: selected(ctx) if test(ctx) else alternate(ctx)
        return None

    def _conditional_dict_call(self, env, node):
        def member(value):
            return self._conditional_collection(env, value) or self._conditional_member(env, value)

        positional = [member(arg) for arg in node.args]
        fields = [(kwarg.key, member(kwarg.value)) for kwarg in node.kwargs]
        extra_positional = member(node.dyn_args) if node.dyn_args is not None else lambda ctx: ()
        extra_fields = member(node.dyn_kwargs) if node.dyn_kwargs is not None else lambda ctx: {}
        evaluate_call = self._conditional_member(env, node)

        def evaluate(ctx):
            if "dict" in ctx:
                return evaluate_call(ctx)
            return _jinja_dict(*(value(ctx) for value in positional), *extra_positional(ctx),
                               **{key: value(ctx) for key, value in fields}, **extra_fields(ctx))

        return evaluate

    def _conditional_list(self, text, env, ctx, strict):
        key = (text, env, strict)
        if key not in self._condition_list_cache:
            nodes = jinja2.nodes
            parsed = env.parse(text)
            evaluate = None
            if len(parsed.body) == 1 and isinstance(parsed.body[0], nodes.Output):
                output = parsed.body[0].nodes
                if len(output) == 1:
                    evaluate = self._conditional_collection(env, output[0])
            self._condition_list_cache[key] = evaluate
        evaluate = self._condition_list_cache[key]
        if evaluate is None:
            return _NO_CONDITIONAL_LIST

        result = _concretize(evaluate(ctx))
        if _condition_contains_string(result, _UntrustedConditionValue):
            self._untrusted_task_interpolation = True
        return self._observe_derived_value(result, ctx)

    def _observe_derived_value(self, value, ctx):
        if self._runtime is not None and type(value) in (dict, list, tuple):
            return _lazy_wrap(_mark_unsafe(value, preserve_views=True), self._runtime, ctx)
        return value

    def _has_lookup_call(self, text):
        if not _looks_templated(text) or not self._LOOKUP_CALL.search(text):
            return False
        if text not in self._lookup_templates:
            nodes = jinja2.nodes
            has_lookup = defer_lookup = False
            try:
                pending = [(self.env.parse(text), False, False)]
                while pending:
                    node, in_lookup, composed = pending.pop()
                    if (isinstance(node, nodes.Call) and isinstance(node.node, nodes.Name)
                            and node.node.name in ("lookup", "query", "q")):
                        has_lookup = True
                        in_lookup = True
                        if not node.args or not isinstance(node.args[0], nodes.Const):
                            defer_lookup = True
                            break
                    if in_lookup and isinstance(node, nodes.Const) and isinstance(node.value, str):
                        # Lookup terms are templated after Jinja constructs them.
                        # Their rendered shape may differ from any single literal.
                        if _looks_templated(node.value) or (composed and "{" in node.value):
                            defer_lookup = True
                            break
                    composed = composed or (in_lookup and (isinstance(node, (nodes.Concat, nodes.Add))
                                                            or isinstance(node, nodes.Filter) and node.name == "join"))
                    pending.extend((child, in_lookup, composed) for child in node.iter_child_nodes())
            except RecursionError:
                # The parser may succeed later with a shallower call stack.
                return False
            except jinja2.TemplateSyntaxError:
                # Report a parser error only if the value is used.
                pass
            self._lookup_templates[text] = has_lookup, defer_lookup
        return self._lookup_templates[text][0]

    def _contains_mixed_lookup(self, inherited, overrides, role_layers):
        # Scope maps may contain an entire inventory. A template that can
        # access one needs lazy binding without inspecting the map itself.
        cache = self._inherited_lookup_scans
        for key in cache.keys() - inherited.keys():
            del cache[key]
        scope = {**inherited, **overrides} if overrides else inherited
        for key, value in scope.items():
            if key in ("vars", "hostvars"):
                continue
            # Facts can change in place. Scan task overrides independently.
            if key != "ansible_facts" and key not in overrides and isinstance(
                    value, (dict, list, tuple)):
                previous, was_role_data, needs_deferral = cache.get(key, (None, False, False))
                if previous is not value:
                    plain_role_data = (type(value) in (dict, list, tuple)
                                       and any(layer.get(key) is value for layer in role_layers))
                    # Compiled tasks can deserialize equal copies of raw role
                    # data. Live variables can contain views with lazy equality.
                    if not (plain_role_data and was_role_data and type(value) is type(previous)
                            and value == previous):
                        needs_deferral = self._value_needs_lookup_deferral(value)
                    cache[key] = value, plain_role_data, needs_deferral
            else:
                needs_deferral = self._value_needs_lookup_deferral(value)
            if needs_deferral:
                return True
        return False

    def _value_needs_lookup_deferral(self, value):
        pending = [value]
        seen = set()
        while pending:
            value = pending.pop()
            if isinstance(value, (_LazyTplDict, _LazyTplList)):
                value = value._raw
            if type(value) in (str, _PlayVarTemplate, _TaskVarTemplate, _BlockVarTemplate):
                stripped = value.strip()
                if _looks_templated(stripped) and self._SCOPE_REFERENCE.search(stripped):
                    return True
                if self._has_lookup_call(stripped):
                    if self._lookup_templates[stripped][1] or _bare_template_expression(stripped, lex=self.env.lex) is None:
                        return True
            elif type(value) in (dict, list, tuple) and id(value) not in seen:
                seen.add(id(value))
                if type(value) is dict:
                    if len(value) == 1 and ("__ansiroll_unsafe__" in value or "__ansiroll_vault__" in value):
                        continue
                    pending.extend(value.values())
                else:
                    pending.extend(value)
        return False

    def _render_string(self, text, ctx, strict=False, *, file_newline=None, file_options=(), file_header=False):
        stripped = text.strip()
        keyword_template = ctx.get(_CHECK_MODE_TEMPLATE) if file_newline is None else None
        native_keyword = keyword_template is True
        legacy_native_keyword = keyword_template is _LEGACY_NATIVE_KEYWORD
        loop_control = file_newline is None and ctx.get(_LOOP_CONTROL_TEMPLATE)
        legacy_loop_control = loop_control and _legacy_templating()
        non_native_loop_control = legacy_loop_control and _legacy_non_native(ctx)
        tracking = self._untrusted_task_interpolation is not None
        lazy_names = tracking or bool(ctx.get(_DEFER_LOOKUP_NAMES)) or _LEGACY_SETUP_TEMPLATE in ctx
        if lazy_names:
            env = self._strict_conditional_env if strict else self._conditional_env
        else:
            env = self._strict_env if strict else self.env
        legacy_setup = file_newline is None and _LEGACY_SETUP_TEMPLATE in ctx
        setup_header = legacy_setup and text.startswith("#jinja2:")
        template_source = text
        native_setup = False
        setup_string_filters = ()
        if legacy_setup:
            text, env = _legacy_setup_template_parts(text, env, partial(_warn_setup_template, ctx))
            stripped = text.strip()
            if setup_header and _core_at_least(2, 15, 2) and not _has_template_delimiter(text, env):
                return template_source
            config = ctx.get("__ansiroll_controller_config") or {}
            native_setup = config.get("DEFAULT_JINJA2_NATIVE") is True
            if native_setup or _core_at_least(2, 13):
                setup_string_filters = tuple(config.get("STRING_TYPE_FILTERS", _LEGACY_STRING_FILTERS))
        native_file = file_newline is not None and not _legacy_templating()
        if native_keyword or legacy_native_keyword:
            config = ctx.get("__ansiroll_controller_config") or {}
            string_filters = (frozenset(config.get("STRING_TYPE_FILTERS", _LEGACY_STRING_FILTERS))
                              if legacy_native_keyword else None)
            text_capture = legacy_native_keyword and not config.get("ansiroll_native_capture", True)
            key = (env, native_keyword, string_filters, text_capture)
            if key not in self._keyword_environments:
                keyword_env = env.overlay()
                keyword_env._ansiroll_legacy_text_capture = text_capture
                if native_keyword:
                    keyword_env.context_class = _KeywordContext
                    keyword_env.getattr = partial(self._keyword_member, env.getattr)
                    keyword_env.getitem = partial(self._keyword_member, env.getitem)
                else:
                    keyword_env.filters = _LegacyNativeFilters(env.filters, string_filters)
                keyword_env.keep_trailing_newline = False
                keyword_env.trim_blocks = True
                keyword_env.concat = _concat_keyword_segments if native_keyword else _concat_legacy_keyword_segments
                # The generated buffers use Jinja's concatenator through Core
                # 2.12. The outer keyword still uses Ansible's final conversion.
                keyword_env._ansiroll_keyword_capture = keyword_env.concat
                if text_capture:
                    keyword_env._ansiroll_keyword_capture = "".join
                elif legacy_native_keyword and not _core_at_least(2, 13):
                    keyword_env._ansiroll_keyword_capture = _concat_legacy_jinja_capture
                keyword_env.finalize = _concretize
                keyword_env.code_generator_class = (
                    _ConditionalKeywordCodeGenerator if lazy_names else _KeywordCodeGenerator)
                self._keyword_environments[key] = keyword_env
            env = self._keyword_environments[key]
        if file_newline is not None:
            key = (env, file_newline, file_options, native_file)
            if key not in self._file_environments:
                settings = {"newline_sequence": file_newline, "keep_trailing_newline": False, **dict(file_options)}
                file_env = env.overlay()
                for option, value in settings.items():
                    setattr(file_env, option, value)
                if native_file:
                    file_env.code_generator_class = _ConditionalFileCodeGenerator if lazy_names else _FileCodeGenerator
                    file_env.concat = _concat_file_output
                    file_env.finalize = _concretize
                    file_filters = {name: _wrap_filter(_file_string_filter)
                                    for name in ("string", "ansible.builtin.string")
                                    if env.filters.get(name) is _string_filter}
                    first = jinja2.filters.FILTERS["first"]
                    if env.filters.get("first") is first:
                        file_filters["first"] = wraps(first)(_wrap_filter(first))
                    file_env.filters = ChainMap(file_filters, env.filters)
                    file_env._ansiroll_concat_expression = _concat_file_expression
                self._file_environments[key] = file_env
            env = self._file_environments[key]
        expr = None
        legacy_header = file_header and not native_file
        if (not (legacy_header or legacy_setup)
                and (keyword_template is None or text == stripped)
                and env.variable_start_string == "{{" and env.variable_end_string == "}}"):
            expr = _bare_template_expression(stripped, lex=env.lex, verify=file_newline is not None)
        template_options = (strict, lazy_names, file_newline, file_options, native_file, native_keyword,
                            legacy_native_keyword, legacy_setup)
        template_key = (template_source, setup_header, native_setup, setup_string_filters, *template_options)
        # A bare "{{ expr }}" returns the native object (list/dict/int/...).
        has_lookup = self._has_lookup_call(stripped)
        legacy_bare = native_bare = False
        if expr is not None:
            try:
                legacy_bare = (file_newline is None and (keyword_template is None or legacy_loop_control)
                               and _legacy_templating())
                if legacy_bare and text != stripped:
                    tokens = list(env.lex(text))
                    # Core's lexer drops one final newline before concatenation.
                    if env.keep_trailing_newline and tokens[-1][1:] == ("data", "\n"):
                        tokens.pop()
                    legacy_bare = all(kind != "data" for _, kind, _ in tokens)
                config = ctx.get("__ansiroll_controller_config") or {}
                native_bare = legacy_bare and config.get("DEFAULT_JINJA2_NATIVE") is True
                if native_bare or non_native_loop_control:
                    string_filters = frozenset(config.get("STRING_TYPE_FILTERS", _LEGACY_STRING_FILTERS))
                    key = (env, string_filters)
                    if key not in self._legacy_native_expression_environments:
                        native_env = env.overlay()
                        native_env.filters = _LegacyNativeFilters(env.filters, string_filters)
                        self._legacy_native_expression_environments[key] = native_env
                    env = self._legacy_native_expression_environments[key]
                if tracking and ("[" in expr or "(" in expr or "+" in expr or "{" in expr):
                    sequence = self._conditional_list(text.strip(), env, ctx, strict)
                    if sequence is not _NO_CONDITIONAL_LIST:
                        return sequence
                expr_key = (expr, env, *template_options)
                compiled = self._expr_cache.get(expr_key)
                if compiled is None:
                    compiled = env.compile_expression(expr, undefined_to_none=False)
                    self._expr_cache[expr_key] = compiled
                if native_bare:
                    previous_unsafe = self._native_inline_unsafe
                    self._native_inline_unsafe = False
                    try:
                        result = compiled(ctx)
                        if self._native_inline_unsafe and isinstance(result, _LegacyNativeText):
                            result = _LegacyNativeUnsafeText(result)
                    finally:
                        self._native_inline_unsafe = (None if previous_unsafe is None
                                                     else previous_unsafe or self._native_inline_unsafe)
                else:
                    result = compiled(ctx)
            except _SetupLookupError:
                raise
            except Exception as e:
                # Capture evaluation errors without replaying lookups.
                return _captured_jinja_error(e, syntax=isinstance(e, jinja2.TemplateSyntaxError))
        else:
            try:
                tmpl = self._template_cache.get(template_key)
                if tmpl is None:
                    if legacy_setup:
                        env = env.overlay()
                        env.code_generator_class = _ConditionalFileCodeGenerator
                        env.concat = _concat_legacy_setup_native if native_setup else _concat_legacy_setup_text
                        env._ansiroll_concat_expression = _concat_legacy_setup_expression
                        if native_setup:
                            env.finalize = _concretize
                        filters = _PluginDict("filter", self._plugin_errors["filter"])
                        filters.update(env.filters)
                        for name, fn in _ANSIBLE_FILTERS.items():
                            if "." not in name:
                                builtin = filters.setdefault("ansible.builtin." + name, _wrap_filter(fn))
                                if _core_at_least(2, 14):
                                    filters["ansible.legacy." + name] = dict.get(filters, name, builtin)
                        if _core_at_least(2, 14):
                            for name in self._baked_plugin_names["filter"]:
                                filters.setdefault("ansible.legacy." + name, filters[name])
                        env.filters = _LegacyNativeFilters(filters, setup_string_filters)
                        tests = _PluginDict("test", self._plugin_errors["test"])
                        tests.update(env.tests)
                        for name, fn in _ANSIBLE_TESTS.items():
                            if "." not in name:
                                builtin = tests.setdefault("ansible.builtin." + name, _preserve_setup_lookup_marker(fn))
                                if _core_at_least(2, 14):
                                    tests["ansible.legacy." + name] = dict.get(tests, name, builtin)
                        if _core_at_least(2, 14):
                            for name in self._baked_plugin_names["test"]:
                                tests.setdefault("ansible.legacy." + name, tests[name])
                        env.tests = tests
                    tmpl = env.from_string(text)
                    self._template_cache[template_key] = tmpl
                if native_file:
                    # Bundled Jinja uses the global text concatenator in
                    # Template.render, even when the overlay has a native one.
                    result = _concat_file_output(tmpl.root_render_func(tmpl.new_context(ctx)))
                elif native_keyword or legacy_native_keyword:
                    result = env.concat(tmpl.generate(ctx))
                elif legacy_setup:
                    result = tmpl.environment.concat(tmpl.root_render_func(tmpl.new_context(ctx)))
                else:
                    result = tmpl.render(ctx)
            except jinja2.TemplateError as e:
                return _captured_jinja_error(
                    e, syntax=isinstance(e, jinja2.TemplateSyntaxError)
                )
            except _SetupLookupError:
                raise
            except Exception as e:
                if not has_lookup:
                    raise
                return _captured_jinja_error(e)
        try:
            result = _concretize(result)
            if legacy_bare and isinstance(result, range):
                result = list(result)
            if legacy_native_keyword and isinstance(result, _Omit) and text.endswith("\n"):
                # Legacy Core compares the padded placeholder as text.
                result = str(result)
            if legacy_native_keyword and expr is None:
                result = _restore_legacy_native_newlines(result, text)
            elif legacy_native_keyword or native_bare or (legacy_loop_control and expr is None
                    and (ctx.get("__ansiroll_controller_config") or {}).get("DEFAULT_JINJA2_NATIVE") is True):
                result = _finalize_legacy_native_text(result, text)
            if legacy_setup and not native_setup and not _core_at_least(2, 13):
                result = _convert_legacy_setup_result(result)
            if non_native_loop_control and isinstance(result, str) and not isinstance(result, _LegacyNativeText):
                if result in ("True", "False"):
                    result = result == "True"
            if loop_control and isinstance(result, str) and not isinstance(result, _Omit):
                missing = (len(text) - len(text.rstrip("\n"))) - (len(result) - len(result.rstrip("\n")))
                if missing > 0:
                    result = type(result)(result + "\n" * missing)
            if _legacy_non_native(ctx) and _contains_datetime_value(result):
                result = str(_fail_on_undef(result, allow_missing=not _core_at_least(2, 13)))
            if file_newline is not None and expr is not None:
                # The lexer applies whitespace controls before deciding whether
                # a native result needs text conversion.
                tokens = list(env.lex(text))
                prefix = tokens[0][2] if tokens[0][1] == "data" else ""
                suffix = tokens[-1][2] if tokens[-1][1] == "data" else ""
                prefix = prefix.replace("\n", env.newline_sequence)
                suffix = suffix.replace("\n", env.newline_sequence)
                legacy = _legacy_templating()
                if (prefix or suffix) and not legacy:
                    result = _concat_file_output(part for part in (prefix, result, suffix)
                                                 if not isinstance(part, str) or part)
                elif prefix or suffix:
                    if _core_at_least(2, 13):
                        _fail_on_undef(result)
                    result = prefix + str(_finalize_text_segment(ctx, result)) + suffix
                elif legacy and (isinstance(result, _Omit) or text.endswith("\n")):
                    result = (str(_finalize_text_segment(ctx, result)) if result is None
                              else str(_as_text(result)))
            if file_newline is not None and isinstance(result, str) and not isinstance(result, _Omit):
                source_newlines = len(text) - len(text.rstrip("\n"))
                if file_header and source_newlines == len(text):
                    # Removing the header also consumed a trailing LF.
                    source_newlines += 1
                result_newlines = len(result) - len(result.rstrip("\n"))
                # Core 2.14–2.18 restore using the overlay's newline sequence.
                restored_newline = env.newline_sequence if not native_file and _core_at_least(2, 14) else file_newline
                result += restored_newline * (source_newlines - result_newlines)
            if legacy_setup and isinstance(result, str) and not isinstance(result, _Omit):
                source_newlines = len(template_source) - len(template_source.rstrip("\n"))
                result_newlines = len(result) - len(result.rstrip("\n"))
                if source_newlines > result_newlines:
                    result += env.newline_sequence * (source_newlines - result_newlines)
            if self._untrusted_task_interpolation and type(result) in (dict, list, tuple):
                # Filter-produced containers can outlive this member's tracking
                # when a later assertion member reads a cached alias.
                result = self._observe_derived_value(_mark_unsafe(result, condition_text=True), ctx)
        except jinja2.TemplateError as e:
            return _captured_jinja_error(
                e, syntax=isinstance(e, jinja2.TemplateSyntaxError)
            )
        return result

    def evaluate(self, expr, ctx, strict=False):
        """Evaluate a single boolean-ish expression (used for when/changed_when)."""
        if isinstance(expr, bool):
            return expr
        expr = str(expr)
        ctx = self._play_var_scope(ctx, strict)
        lazy_names = bool(ctx.get(_DEFER_LOOKUP_NAMES))
        expr_key = (expr, strict, lazy_names, None)
        previous = self._current_ctx
        self._current_ctx = ctx
        try:
            compiled = self._expr_cache.get(expr_key)
            if compiled is None:
                if lazy_names:
                    env = self._strict_conditional_env if strict else self._conditional_env
                else:
                    env = self._strict_env if strict else self.env
                compiled = env.compile_expression(expr, undefined_to_none=False)
                self._expr_cache[expr_key] = compiled
            return compiled(ctx)
        finally:
            self._current_ctx = previous


def _is_undef(v):
    return isinstance(v, jinja2.Undefined)


def _as_text(v):
    """Coerce a rendered value to text for writing to a file."""
    if isinstance(v, str):
        return v
    if _is_undef(v):
        # A captured render error or undefined value fails, never writes "".
        v._fail_with_undefined_error()
    if v is None:
        return ""
    if isinstance(v, (dict, list, _LazyMappingEntries, _RawSnapshotMapping, _RawSnapshotList)):
        return json.dumps(v, **_view_json_options({}))
    if isinstance(v, bool):
        return "true" if v else "false"
    return str(v)


_SEQUENCE_SHORTCUT_RE = re.compile(
    r"^((0?x?[0-9a-fA-F]+)-)?(0?x?[0-9a-fA-F]+)(/(0?x?[0-9a-fA-F]+))?(:(.+))?$"
)


def _sequence_int(value):
    text = str(value)
    if text.startswith(("0x", "0X")):
        return int(text, 16)
    if len(text) > 1 and text[0] == "0" and text[1].isdigit():
        return int(text, 8)
    return int(text, 10)


def _sequence_items(term):
    opts = {"start": 1, "stride": 1, "format": "%d"}
    match = _SEQUENCE_SHORTCUT_RE.match(term)
    if match:
        _all_start, start, end, _all_stride, stride, _all_format, fmt = match.groups()
        if start is not None:
            opts["start"] = _sequence_int(start)
        opts["end"] = _sequence_int(end)
        if stride is not None:
            opts["stride"] = _sequence_int(stride)
        if fmt is not None:
            opts["format"] = fmt
    else:
        seen = {}
        for part in shlex.split(term):
            key, sep, value = part.partition("=")
            if not sep or key not in ("start", "end", "stride", "count", "format"):
                raise ValueError("unrecognized arguments to with_sequence: %s" % term)
            seen[key] = value
        for key, value in seen.items():
            if key == "format":
                opts[key] = value
            else:
                opts[key] = _sequence_int(value)

    has_count = "count" in opts
    has_end = "end" in opts
    if not has_count and not has_end:
        raise ValueError("must specify count or end in with_sequence")
    if has_count and has_end:
        raise ValueError("can't specify both count and end in with_sequence")
    if has_count:
        count = opts["count"]
        if count == 0:
            return []
        opts["end"] = opts["start"] + count * opts["stride"] - 1

    start = opts["start"]
    end = opts["end"]
    stride = opts["stride"]
    fmt = opts["format"]
    if stride == 0:
        return []
    if stride > 0 and end < start:
        raise ValueError("to count backwards make stride negative")
    if stride < 0 and end > start:
        raise ValueError("to count forward don't make stride negative")
    if fmt.count("%") != 1:
        raise ValueError("bad formatting string: %s" % fmt)

    stop = end + (1 if stride > 0 else -1)
    return [fmt % i for i in range(start, stop, stride)]


def _accelerated_module_names(value=None):
    value = os.environ.get("ANSIROLL_ACCELERATED_MODULES", "") if value is None else value
    names = {part.strip().split(".")[-1] for part in str(value).split(",")
             if part.strip()}
    if "none" in names:
        return set()
    if "all" in names:
        from ansiroll.accelerated_modules import NAMES
        return set(NAMES)
    return names


class Runtime:
    def __init__(self, modules, ansiballz_code, host_vars, python=None,
                 check_mode=False, diff_mode=False, on_result=None, become_password=None, profile=False,
                 extra_vars=None, skip_run_once=False, pretty=False,
                 module_bundle=None, resource_reader=None,
                 host_var_overrides=None, native_only=False, inventory_defaults=None, inventory_host=None,
                 inventory_alias_play=None, standalone_delegated_facts=None, delegated_ansible_facts_overrides=None):
        self.modules = modules
        # Standalone defaults are available to tasks without entering the host
        # state that deferred vars-file selectors read and later plays inherit.
        self._inventory_defaults = inventory_defaults or {}
        self.vars = dict(host_vars or {})
        self._play_var_names = set()
        self._replayed_play_vars = {}
        self._initial_host_vars = self._task_host_vars()
        self._legacy_omit_token = self._initial_host_vars.get("omit", _OMIT)
        self._vars_file_host_vars = self._initial_host_vars
        self.python = python or sys.executable
        self.check_mode = check_mode
        self._invocation_check_mode = check_mode
        self._copy_transfer_check_mode = None
        self._copy_content_diff_mode = None
        self.diff_mode = diff_mode
        self.on_result = on_result
        self.become_password = become_password
        self.become_user = "root"
        self.profile = bool(profile)
        self.profile_totals = {}
        self.task_profile_totals = {}
        self.task_wall_totals = {}
        self.engine_profile = {
            "workers_started": 0,
            "worker_identities": {},
            "worker_auth": 0.0,
            "worker_spawn": 0.0,
            "worker_bundle": 0.0,
            "worker_startup": 0.0,
        }
        self.extra_vars = dict(extra_vars or {})
        self._playbook_dir = None
        # The controller passes its nonpersistent fact cache separately from
        # the flattened host snapshot. Those values (set_fact/register) outrank
        # play vars, a distinction that is otherwise lost after serialization.
        self._set_fact_overrides = dict(host_var_overrides or {})
        self._delegated_ansible_facts_overrides = (set() if delegated_ansible_facts_overrides is None
                                                  else delegated_ansible_facts_overrides)
        # include_vars results: above task vars, below set_fact/register.
        self._include_vars_layer = {}
        self._module_fact_layer = {}
        self._standalone_host_state = None
        self._standalone_delegated_facts = standalone_delegated_facts
        self._facts_gathered = False
        self.native_only = bool(native_only)
        self._task_provenance = {}
        self._task_diff_modes = {}
        self.skip_run_once = bool(skip_run_once)
        self.pretty = bool(pretty)
        self.module_bundle = module_bundle
        self.resource_reader = resource_reader
        self.accelerated_modules = _accelerated_module_names()
        self._pretty_last_uuid = None
        self._pretty_items_uuid = None
        self._workers = {}           # False or (True, user) -> worker state
        self._become_required_cache = {}
        self._module_env = None      # resolved `environment:` for the running task
        self._module_source_bytes = None  # baked unarchive input for the next worker call
        self._errors_cleared = False  # set by `meta: clear_host_errors`
        self.delegate_fn = None      # agent mode: run delegated/controller tasks via the channel
        self.unarchive_fallback_fn = None  # resolve a missing controller archive through the native action
        self.gather_setup_fn = None  # resolve implicit setup options using controller task scope
        self.delegate_on_target = False
        self.controller_source_fn = None  # fetch runtime-created controller files in agent mode
        self.controller_vars_files_fn = None
        self.on_task_start = None
        self.on_rescue = None
        self.on_rescue_overrides = None
        self._executed_task_args = None
        self._started_task_name = (None, None)
        self.on_warning = lambda message: sys.stderr.write("[WARNING]: %s\n" % message)
        self.templater = _Templater()
        self.templater._runtime = self
        self.handlers = []
        # Hand-built runtime nodes can supply block conditions independently;
        # parsed tasks already carry the accumulated conditions from Ansible.
        self._inherited_when = []
        self._handler_blocks = []
        self._handler_names = {}  # successfully rendered aliases, indexed by invocation
        self.notified = []  # ordered, de-duplicated pending notifications
        self._notified_handlers = set()  # indexes into self.handlers
        self._flushing = False
        self._allow_broken_conditionals = None
        self._strict_var_resolution = False
        self.stats = {"ok": 0, "changed": 0, "failures": 0, "skipped": 0,
                      "unreachable": 0, "rescued": 0, "ignored": 0}
        self.host = inventory_host or self._initial_host_vars.get("inventory_hostname") or _hostname()
        self._inventory_alias_play = inventory_alias_play
        if inventory_alias_play is not None:
            self._register_play_plugins(inventory_alias_play)
            self.host = _standalone_inventory_alias(self.templater, self.vars["inventory_hostname"], self.host,
                                                    self._task_host_vars(), self.extra_vars, inventory_alias_play)
            self.vars["inventory_hostname"] = _mark_unsafe(self.host)
            short = _mark_unsafe(_inventory_hostname_short(self.host))
            self._inventory_defaults = {**self._inventory_defaults, "inventory_hostname_short": short}
            self.vars.setdefault("inventory_hostname_short", short)
            self._initial_host_vars = self._task_host_vars()
            self._vars_file_host_vars = self._initial_host_vars
        self.failed = False
        self.unreachable = False
        if self.become_password is None:
            # Fall back to ansible_become_pass from the vars (e.g. baked group_vars),
            # so direct runs don't need ANSIROLL_BECOME_PASS in the environment.
            bp = self.extra_vars.get("ansible_become_pass",
                                     self.vars.get("ansible_become_pass"))
            if bp is not None:
                try:
                    for _ in range(5):  # vars may point at other vars
                        if not (isinstance(bp, str) and "{{" in bp):
                            break
                        bp = self.template(bp, self.ctx(self.extra_vars, standalone_startup=True))
                    self.become_password = str(bp)
                except Exception:
                    pass

    # ---- context / templating -------------------------------------------
    def _task_host_vars(self):
        values = {**self._inventory_defaults, **self.vars}
        if ("inventory_hostname" in self._inventory_defaults and not values["inventory_hostname"]
                and "inventory_hostname" not in self._play_var_names):
            values["inventory_hostname"] = self._inventory_defaults["inventory_hostname"]
        return values

    def ctx(self, *overlays, base=None, standalone_startup=False):
        d = self._task_host_vars() if base is None else dict(base)
        for o in overlays:
            if o:
                d.update(o)
        self._pin_magic_vars(d)
        d.setdefault("omit", _OMIT)
        if "hostvars" not in d:
            d["hostvars"] = {self.host: dict(d)}
        if standalone_startup and self._standalone_delegated_facts:
            d["hostvars"] = self._standalone_delegated_hostvars(d, dynamic=False)
        if "vars" not in d:
            d["vars"] = _vars_snapshot(d)
        return d

    def _pin_magic_vars(self, ctx):
        # Ansible ranks playbook_dir above play, block and task vars, set_fact and registers.
        if self._playbook_dir:
            ctx["playbook_dir"] = self._playbook_dir

    def _store_register(self, task, result):
        name = task.get("register")
        if name:
            self.vars[name] = _registered_result(task, result, current=False)
            # Registered vars live in the nonpersistent fact cache, like
            # set_fact: they outrank play/role/block/task vars.
            self._set_fact_overrides[name] = self.vars[name]

    def template(self, value, ctx, _seen=None, strict=False, *, fail_fast=False, comment_only=False):
        if isinstance(value, (dict, list, tuple)):
            if _seen is None:
                _seen = set()
            if id(value) in _seen:  # cycles (e.g. hostvars references the ctx)
                return value
            _seen.add(id(value))
        if isinstance(value, dict):
            if set(value.keys()) == {"__ansiroll_unsafe__"}:
                return _UntrustedConditionValue(
                    value["__ansiroll_unsafe__"]
                )  # `!unsafe`: never templated
            if set(value.keys()) == {"__ansiroll_vault__"}:
                return value
            # Ansible leaves mapping keys literal.
            return {_mark_unsafe_key(k): self.template(v, ctx, _seen, strict, fail_fast=fail_fast)
                    for k, v in value.items()}
        if isinstance(value, list):
            return [self.template(v, ctx, _seen, strict, fail_fast=fail_fast) for v in value]
        if isinstance(value, tuple):
            return tuple(self.template(v, ctx, _seen, strict, fail_fast=fail_fast) for v in value)
        if isinstance(value, str):
            out = self.templater.render_string(value, ctx, strict=strict, comment_only=comment_only)
            if isinstance(out, (dict, list, tuple, _RawSnapshotMapping, _RawSnapshotList)) and out is not value:
                # A bare expression returned a container that may hold lazy
                # variable views -- resolve them now that it is used.  The
                # result is data and is never templated again.
                out = _mark_unsafe(out)
            return _fail_on_undef(out) if fail_fast else out
        return _fail_on_undef(value) if fail_fast else value

    def template_vars(self, d, ctx, dynamic=False, higher_vars=None, defer=False, block_vars=False):
        """Prepare variables with lazy containers and optional deferred templates.

        Legacy non-native templating also keeps scalar sources so its raw
        single-variable type check sees the original value. Loop task scalars
        can stay raw without creating a play-vars view.
        """
        d = d or {}
        base = dict(ctx)
        base.update(d)
        base.update(higher_vars or {})
        self._pin_magic_vars(base)
        out = {}
        legacy = _legacy_non_native(base)
        for k, v in d.items():
            if isinstance(v, str) and dynamic and ("{{" in v or "{%" in v):
                out[k] = _PlayVarTemplate(v)
            elif defer and type(v) is str and _looks_templated(v):
                out[k] = _BlockVarTemplate(v) if block_vars else _TaskVarTemplate(v)
            elif isinstance(v, str) and not (legacy or defer):
                out[k] = self.templater.render_string(v, base)
            elif isinstance(v, dict) and set(v.keys()) == {"__ansiroll_unsafe__"}:
                out[k] = _UntrustedConditionValue(v["__ansiroll_unsafe__"])
            else:
                out[k] = _lazy_container(v, self, base, dynamic or defer, task_vars=defer)
                if block_vars and isinstance(out[k], (_LazyTplDict, _LazyTplList)):
                    out[k]._block_vars = True
        return out

    @contextmanager
    def _strict_vars(self):
        previous = self._strict_var_resolution
        self._strict_var_resolution = True
        try:
            yield
        finally:
            self._strict_var_resolution = previous

    def when(self, conds, ctx, strict=False, keyword="when"):
        """All conditions true?  An evaluation error raises: the raw error in
        strict mode (changed_when/failed_when), else ConditionalError, which
        fails the task like Ansible instead of silently skipping it."""
        for cond in (conds or []):
            try:
                if not self._condition(cond, ctx, strict, keyword):
                    return False
            except ConditionalError:
                raise
            except Exception as ex:
                if strict:
                    raise
                raise ConditionalError(_conditional_error_message(cond, ex, keyword))
        return True

    def _broken_conditionals_allowed(self, ctx):
        if self._allow_broken_conditionals is not None:
            return self._allow_broken_conditionals
        config = ctx.get("__ansiroll_controller_config") or {}
        return _to_bool(config.get("ALLOW_BROKEN_CONDITIONALS", False))

    def _condition(self, cond, ctx, strict=False, keyword="when"):
        modern = _core_at_least(2, 19)
        until = keyword == "until"
        # Modern `until` resolves variables strictly: an undefined one is an error, not a falsy result.
        strict_vars = until and modern
        allow_broken = modern and self._broken_conditionals_allowed(ctx)
        if isinstance(cond, (_UnsafeTemplate, _UntrustedConditionValue)):
            raise UntrustedConditional(
                "Encountered untrusted template or expression."
            )
        if (
                isinstance(cond, dict)
                and set(cond) == {"__ansiroll_untrusted_condition__"}):
            raise UntrustedConditional(
                "Encountered untrusted template or expression."
            )
        trusted_template = (isinstance(cond, dict)
                            and set(cond) == {"__ansiroll_trusted_condition__"})
        if trusted_template:
            cond = cond["__ansiroll_trusted_condition__"]
        # Like Ansible, refuse conditionals with embedded templates: the
        # expression may come from untrusted data (template injection).
        if isinstance(cond, str) and ("{{" in cond or "{%" in cond):
            if not trusted_template:
                raise UntrustedConditional(
                    "Conditional %r is an untrusted template or expression and "
                    "cannot be evaluated." % cond)
            if self._direct_previous_register(cond, ctx):
                raise UntrustedConditional("Encountered untrusted template or expression.")
            result = self.templater.render_conditional_template(cond, ctx, strict=strict_vars)
            # Assert accepts an indirected list of expressions (for
            # example `that: "{{ expression_list }}"`). Evaluate the
            # resolved members as conditions rather than treating the
            # non-empty list itself as truthy.
            if (keyword is None or not modern) and not until and isinstance(result, (list, tuple)):
                return self.when(list(result), ctx, strict=strict,
                                 keyword=keyword)
            if modern and (result is None or
                           isinstance(result, str) and not result.strip()):
                if allow_broken:
                    return True
                raise _BrokenConditional("Empty conditional expressions are not allowed.")
            if isinstance(result, (_UnsafeTemplate, _UntrustedConditionValue)):
                raise UntrustedConditional(
                    "Encountered untrusted template or expression."
                )
            if isinstance(result, str):
                whole_template = re.match(r"^\s*\{\{.*\}\}\s*$", cond, re.S)
                boolean_text = result.strip().lower() in ("true", "false")
                if whole_template and (modern or not boolean_text):
                    raise UntrustedConditional(
                        "Encountered untrusted template or expression."
                    )
                if boolean_text:
                    if not until or not modern:
                        result = _to_bool(result)
                else:
                    result = self.templater.evaluate(result, ctx, strict=strict_vars)
            if strict and _is_undef(result):
                raise RuntimeError(
                    "The conditional check %r failed: the expression is undefined" % cond)
            return self._condition_truth(result, modern, allow_broken)
        if cond is None or (isinstance(cond, str) and not cond.strip()):
            if modern and not allow_broken and (cond is not None or until):
                raise _BrokenConditional("Empty conditional expressions are not allowed.")
            return True
        if not isinstance(cond, (bool, str)) and modern:
            if not allow_broken:
                raise _BrokenConditional("Conditional expressions must be strings.")
            return bool(_fail_on_undef(self.template(cond, ctx)))
        result = self.templater.evaluate(cond, ctx, strict=strict_vars)
        if strict_vars and _is_undef(result):
            result._fail_with_undefined_error()
        if strict and _is_undef(result):
            raise RuntimeError(
                "The conditional check %r failed: the expression is undefined" % cond)
        return self._condition_truth(result, modern, allow_broken)

    def _direct_previous_register(self, condition, ctx):
        # Preserve the rejection of a register used as the entire condition.
        # Comparisons and other expressions use the renderer's value tracking.
        if not any(isinstance(value, _RegisteredResult) and not value.current for value in ctx.values()):
            return False
        nodes = jinja2.nodes
        try:
            parsed = self.templater.env.parse(condition.strip())
        except jinja2.TemplateError:
            return False
        if len(parsed.body) != 1 or not isinstance(parsed.body[0], nodes.Output):
            return False
        output = parsed.body[0].nodes
        if len(output) != 1:
            return False
        reference = output[0]
        while isinstance(reference, (nodes.Getattr, nodes.Getitem)):
            reference = reference.node
        value = dict.get(ctx, reference.name) if isinstance(reference, nodes.Name) else None
        return isinstance(value, _RegisteredResult) and not value.current

    def _condition_truth(self, result, modern, allow_broken):
        if isinstance(result, bool):
            return result
        if modern and not _is_undef(result):
            if allow_broken:
                return bool(result)
            raise _BrokenConditional(
                "Conditional result (%s) was derived from value of type '%s'. "
                "Conditionals must have a boolean result."
                % (bool(result), _type_name(result))
            )
        return bool(result)

    # ---- result emission -------------------------------------------------
    def _node_name(self, node):
        # Ansible renders task names with host-level vars (never loop items) and
        # keeps the raw template text when a referenced var is undefined.
        name = node.get("name") or node.get("action")
        if node.get("_literal_handler_name") or not (isinstance(name, str) and "{{" in name):
            return name
        try:
            ctx = dict(node.get("role_defaults") or {})
            ctx.update(self.ctx())
            ctx.update(node.get("role_vars") or {})
            ctx.update(node.get("role_params") or {})
            ctx.update(self.extra_vars)
            self._pin_magic_vars(ctx)
            with self._strict_vars():
                return str(_fail_on_undef(self.template(name, ctx, strict=True))) or name
        except Exception:
            return name

    def emit_start(self, node):
        name = self._node_name(node)
        self._started_task_name = (node, name)
        frame = {
            "_ansiroll": True,
            "runtime_id": node.get("runtime_id"),
            "uuid": node.get("uuid"),
            "task": name,
            "action": node.get("action"),
        }
        if self.on_task_start:
            self.on_task_start(frame)
        return name

    def _tally(self, bucket):
        self.stats[bucket] = self.stats.get(bucket, 0) + 1

    def emit(self, node, status, result, item=None, ignored=False, is_item=False, name=None, no_log=None,
             *, loop_item=None, loop_label=_NO_LOOP_LABEL):
        # Reporting only; recap tallies are applied explicitly by the caller so
        # rescued/ignored/loop semantics match Ansible.
        emitted_result = _result_with_module_fields(result)
        include_register = None
        native_text = (_LegacyNativeText if _legacy_templating()
                       and (self.vars.get("__ansiroll_controller_config") or {}).get("DEFAULT_JINJA2_NATIVE") is True
                       else None)
        native_values = native_text is not None and _contains_wire_types(
            result, (native_text,) + _WIRE_SCALAR_TYPES + _NO_TEMPLATE)
        private_result = None
        include = node.get("type") == "include"
        controller_transport = getattr(self, "_controller_result_transport", False)
        public_loop_item = None
        executor_fields = None
        send_register = self.on_result and include and node.get("register") and not is_item
        if no_log is None:
            no_log = bool(node.get("no_log"))
        if no_log:
            emitted_result = {
                "censored": ("the output has been hidden due to the fact that "
                             "'no_log: true' was specified for this result")
            }
            if is_item:
                item = "(censored due to no_log)"
                emitted_result["_ansible_item_label"] = item
            if send_register:
                include_register = _pack_include_value(
                    result, preserve_scalars=native_text is not None, preserve_unsafe=True,
                    native_text_type=native_text)
        elif include:
            if node.get("loop") is not None:
                if is_item:
                    extended = getattr(result, "extended", None)
                    if extended is not None:
                        emitted_result = {**result, "ansible_loop": _public_loop_metadata(extended)}
                else:
                    emitted_result = _public_loop_result(result)
            if _contains_typed_mapping_keys((emitted_result, item)):
                emitted_result = _public_loop_payload(emitted_result)
                item = _public_loop_payload(item) if item is not None else None
            if send_register and (emitted_result is not result or native_values):
                include_register = _pack_include_value(result, preserve_scalars=True, preserve_unsafe=True,
                                                       native_text_type=native_text)
        if not no_log and not include:
            if loop_item is not None:
                public_loop_item = loop_item.public()
                if not controller_transport:
                    emitted_result = _loop_item_result(result, public_loop_item)
                    if loop_label is not _NO_LOOP_LABEL:
                        emitted_result.setdefault("_ansible_item_label", loop_label)
                elif getattr(result, "executor_fields", None):
                    fields = result.executor_fields
                    if not _core_at_least(2, 21):
                        fields = fields & {"failed", "msg"}
                    executor_fields = {key: result[key] for key in sorted(fields)}
                    emitted_result = {key: value for key, value in result.items() if key not in executor_fields}
                    emitted_result.update(result.module_fields)
            elif node.get("loop") is not None:
                emitted_result = _public_loop_result(result)
        if controller_transport and not include:
            state = None
            if node.get("register") and not is_item:
                if (no_log or node.get("loop") is not None or emitted_result is not result
                        or _contains_typed_mapping_keys(result) or native_values):
                    state = _result_with_module_fields(result)
            elif isinstance(result.get("ansible_facts"), dict) and (
                    no_log or node.get("loop") is not None
                    or node.get("action", "").rsplit(".", 1)[-1] == "set_fact"):
                state = {key: result[key] for key in ("ansible_facts", "_ansible_facts_cacheable") if key in result}
                if not no_log and not native_values and not _contains_typed_mapping_keys(state):
                    state = None
            if state is not None:
                private_result = _pack_loop_result(
                    state, preserve_scalars=True, preserve_unsafe=True, native_text_type=native_text,
                    on_unsupported=self.on_warning if native_text is not None and not no_log else None)
        if not no_log and not include and (is_item or node.get("loop") is not None or native_text is not None):
            if _contains_typed_mapping_keys(emitted_result):
                emitted_result = _public_loop_payload(emitted_result)
            if _contains_typed_mapping_keys(item):
                item = _public_loop_payload(item)
        if name is None:
            started_node, started_name = self._started_task_name
            name = started_name if started_node is node else self._node_name(node)
        frame = {
            "_ansiroll": True,
            "host": self.host,
            "runtime_id": node.get("runtime_id"),
            "uuid": node.get("uuid"),
            "task": name,
            "action": node.get("action"),
            "status": status,
            "ignored": ignored,
            "is_item": is_item,
            "no_log": no_log,
            "diff_mode": self._task_diff_modes.get(id(node), False),
            "result": emitted_result,
            "provenance": self._task_provenance.get(
                id(node), {"mode": "native-agent"}
            ),
        }
        if item is not None:
            frame["item"] = item
        if not no_log and loop_label is not _NO_LOOP_LABEL:
            frame["item_label"] = (_public_loop_payload(loop_label) if _contains_typed_mapping_keys(loop_label)
                                   else loop_label)
        if self.on_result:
            if not no_log:
                diagnostics = getattr(result, "callback_diagnostics", None)
                if diagnostics:
                    frame["callback_diagnostics"] = diagnostics
                entries = result.get("results") if not is_item and node.get("loop") is not None else None
                if isinstance(entries, list):
                    loop_diagnostics = {
                        str(i): {"summaries": entry.callback_diagnostics, "bindings": entry.diagnostic_bindings}
                        for i, entry in enumerate(entries)
                        if isinstance(entry, _LoopItemResult) and entry.callback_diagnostics
                    }
                    if loop_diagnostics:
                        frame["loop_diagnostics"] = loop_diagnostics
            if public_loop_item is not None and controller_transport:
                frame["loop"] = {
                    "name": public_loop_item.name,
                    "index_name": public_loop_item.index_name, "index": public_loop_item.index,
                    "extended": public_loop_item.extended,
                }
                if executor_fields:
                    frame["executor_fields"] = (_public_loop_payload(executor_fields)
                                                if _contains_typed_mapping_keys(executor_fields) else executor_fields)
            if (node.get("no_log") and status == "ok" and node.get("runtime_id") == "__gather_facts__"
                    and self.controller_vars_files_fn is not None and isinstance(result.get("ansible_facts"), dict)):
                frame["gathered_facts"] = result["ansible_facts"]
            if include_register is not None:
                frame["include_register"] = include_register
            if private_result is not None:
                frame["private_result"] = private_result
            if (not is_item and (not no_log or private_result is not None) and node.get("register")
                    and node.get("action", "").rsplit(".", 1)[-1] == "include_vars"):
                entries = result["results"] if "results" in result else [result]
                references = {}
                for index, entry in enumerate(entries):
                    facts = entry.get("ansible_facts")
                    reference = getattr(facts, "controller_reference", None)
                    if isinstance(facts, _IncludedVars) and reference is not None:
                        references[str(index)] = reference
                if references:
                    frame["included_vars_references"] = references
            self.on_result(frame)
        elif self.pretty:
            self._emit_pretty(frame)
        else:
            sys.stdout.write(RESULT_MARKER + " " + json.dumps(frame, default=str) + "\n")
            sys.stdout.flush()

    def _emit_pretty(self, frame):
        # Ansible-callback-style lines for humans running the compiled file
        # directly (controllers use on_result and never reach this).
        if frame.get("is_item"):
            self._pretty_items_uuid = frame.get("uuid")
        elif frame.get("uuid") == self._pretty_items_uuid:
            # Loop aggregate after per-item lines: Ansible does not print it.
            return
        if frame.get("uuid") != self._pretty_last_uuid:
            self._pretty_last_uuid = frame.get("uuid")
            banner = "TASK [%s] " % (frame.get("task") or frame.get("action") or "")
            sys.stdout.write("\n" + banner + "*" * max(3, 79 - len(banner)) + "\n")
        host = frame.get("host") or self.host
        status = frame.get("status")
        res = frame.get("result") if isinstance(frame.get("result"), dict) else {}
        suffix = ""
        if frame.get("is_item"):
            label = frame.get("item_label", res.get("_ansible_item_label", frame.get("item")))
            if not isinstance(label, str):
                label = json.dumps(label, default=str)
            suffix = " => (item=%s)" % label
        if status in ("failed", "unreachable"):
            line = "fatal: [%s]:%s %s! => %s" % (
                host, suffix, status.upper() if status == "unreachable" else "FAILED",
                json.dumps(res, default=str))
            if frame.get("ignored"):
                line += "\n...ignoring"
        elif status == "skipped":
            line = "skipping: [%s]%s" % (host, suffix)
            if res.get("msg") in ("No items in the list", "All items skipped"):
                line += " => %s" % json.dumps({"msg": res["msg"]})
        else:
            verb = "changed" if status == "changed" else "ok"
            line = "%s: [%s]%s" % (verb, host, suffix)
            if frame.get("action") == "debug":
                shown = {k: v for k, v in res.items()
                         if not k.startswith("_") and k not in ("changed", "failed")}
                line += " => %s" % json.dumps(shown, default=str, indent=4)
        sys.stdout.write(line + "\n")
        sys.stdout.flush()

    # ---- execution -------------------------------------------------------
    def _register_play_plugins(self, play):
        if play.get("jinja_plugins"):
            plugins = [dict(plugin, source=self._asset_text(plugin.get("source"))) for plugin in play["jinja_plugins"]]
            self.templater.register_plugins(plugins)

    def run_play(self, play, defer_handlers=False, initial_notified=None):
        invocation_check_mode = self.check_mode
        self._playbook_dir = play.get("playbook_dir")
        self._pin_magic_vars(self.vars)
        if play is not self._inventory_alias_play:
            self._register_play_plugins(play)
        self._inventory_alias_play = None
        self.handlers = []
        self._handler_blocks = []
        self._handler_names.clear()
        self._add_handlers(play.get("handlers", []), {}, False)
        self._error_on_missing_handler = play.get("error_on_missing_handler", True)
        self._allow_broken_conditionals = play.get("allow_broken_conditionals")
        self._notified_handlers = set()
        self._flushing = False
        self._play_become = play.get("become", False)
        if initial_notified:
            # Carry notifications from earlier segments (see the strategy).
            for name in initial_notified:
                if name not in self.notified:
                    self.notified.append(name)
        self.vars["__ansiroll_controller_env"] = play.get("controller_env") or {}
        self.vars["__ansiroll_controller_config"] = (
            play.get("controller_config") or {}
        )
        play_check_mode = play.get("check_mode")
        if play_check_mode is not None:
            if isinstance(play_check_mode, str):
                play_scope = ()
                if self._standalone_host_state is not None:
                    play_scope = (play.get("vars"), self._include_vars_layer, self._set_fact_overrides)
                check_ctx = self.ctx(*play_scope, self.extra_vars, standalone_startup=True)
                play_check_mode = self.template(play_check_mode, check_ctx)
            self.check_mode = _boolean(play_check_mode)
        self._play_var_names.clear()
        self.vars.update(self._visible_module_facts(self._module_fact_layer))
        saved_facts = self.vars.get("ansible_facts")
        gather_cached = (play.get("smart_gathering") and isinstance(saved_facts, dict)
                         and saved_facts.get("_ansible_facts_gathered"))
        timeout_template = play.get("gather_timeout_template") or {}
        controller_files = play.get("controller_vars_files") and self.controller_vars_files_fn is not None
        # The controller snapshot already applies vars-file precedence for setup.
        play_vars = {} if controller_files else dict(play.get("vars") or {})
        deferred_files = play.get("deferred_vars_files") or ()
        ordered_files = play.get("ordered_vars_files", timeout_template.get("vars_files"))
        vars_files = ordered_files if ordered_files is not None else deferred_files
        vars_file_play_vars = play.get("vars_file_play_vars", timeout_template.get("play_vars", play_vars))
        merge_vars_files = (ordered_files is not None and
                            self.vars["__ansiroll_controller_config"].get("DEFAULT_HASH_BEHAVIOUR") == "merge")
        merge_setup_scope = self.vars["__ansiroll_controller_config"].get("DEFAULT_HASH_BEHAVIOUR") == "merge"
        vars_file_defaults = play.get("vars_file_defaults", timeout_template.get("vars_file_defaults")) or {}
        vars_file_magic = play.get("vars_file_magic") or {}
        early_files = {}
        if play.get("gather_facts") and not gather_cached:
            timeout_vars = None
            blocked_timeout_inputs = {}
            option_scope = play.get("gather_setup_scope")
            if (timeout_template or option_scope or ordered_files is not None) and vars_files:
                timeout_vars = self._resolve_deferred_vars_files(
                    vars_file_play_vars, vars_files, early_files,
                    {**vars_file_defaults, **(timeout_template.get("timeout_defaults") or {}),
                     **((option_scope or {}).get("defaults") or {})},
                    blocked_inputs=blocked_timeout_inputs, merge_hashes=merge_vars_files, magic=vars_file_magic,
                    ordered=ordered_files is not None, deferred_entries=deferred_files)
            setup_ctx = self._layered_ctx(self.ctx(play_vars if timeout_template or timeout_vars is None else {},
                                                   timeout_vars))
            if self._standalone_delegated_facts:
                setup_ctx["hostvars"] = self._standalone_delegated_hostvars(setup_ctx, dynamic=False)
                setup_ctx["vars"] = _vars_snapshot(setup_ctx)
            option_contexts = {}
            if option_scope:
                layers = (*option_scope["role_exports"], self.extra_vars, option_scope["magic"])
                option_vars = _f_combine(
                    option_scope["defaults"], play_vars if timeout_vars is None else timeout_vars,
                    *layers, recursive=merge_setup_scope)
                option_ctx = self.ctx(option_vars, base={
                    name: self.vars[name]
                    for name in ("__ansiroll_controller_env", "__ansiroll_controller_config")
                })
                option_blocks = dict(blocked_timeout_inputs)
                for layer in layers:
                    _clear_vars_file_blocks(option_blocks, layer, merge_setup_scope)
                option_ctx["__ansiroll_setup_controller_lookups"] = option_scope.get("controller_lookups")
                option_contexts["gather_subset"] = (option_ctx, option_blocks)
                config = self.vars["__ansiroll_controller_config"]
                facts = self._module_fact_layer
                inject_facts = config.get("INJECT_FACTS_AS_VARS", True)
                visible_facts = facts if inject_facts else {"ansible_local": facts.get("ansible_local", {})}
                host_vars = _f_combine(self._vars_file_host_vars, visible_facts, recursive=merge_setup_scope)
                host_vars["ansible_facts"] = _normalized_facts(facts, preserve_local=True)
                for name in ("__ansiroll_controller_env", "__ansiroll_controller_config"):
                    host_vars[name] = self.vars[name]
                task_vars = _f_combine(option_scope["defaults"], host_vars, play_vars, recursive=merge_setup_scope)
                task_blocks = {}
                if vars_files:
                    task_vars = self._resolve_deferred_vars_files(
                        vars_file_play_vars, vars_files, early_files,
                        {**vars_file_defaults, **option_scope["defaults"]},
                        blocked_inputs=task_blocks, merge_hashes=merge_setup_scope, magic=vars_file_magic,
                        pre_setup_host_vars=host_vars, ordered=ordered_files is not None,
                        deferred_entries=deferred_files,
                    )
                task_layers = (*option_scope["role_exports"], self._include_vars_layer,
                               self._set_fact_overrides, self.extra_vars, option_scope["magic"])
                for layer in task_layers:
                    _clear_vars_file_blocks(task_blocks, layer, merge_setup_scope)
                task_scope = self.ctx(_f_combine(task_vars, *task_layers, recursive=merge_setup_scope), base={})
                task_scope["ansible_search_path"] = option_scope.get("task_search_path") or []
                host_view = _f_combine(
                    {key: value for key, value in host_vars.items()
                     if key != "hostvars" and not key.startswith("__ansiroll_")},
                    self._include_vars_layer, self._set_fact_overrides, self.extra_vars,
                    recursive=merge_setup_scope,
                )
                self._pin_magic_vars(host_view)
                authored_hosts = host_vars.get("hostvars")
                if self._standalone_delegated_facts and isinstance(authored_hosts, str):
                    task_scope["hostvars"] = _StandaloneHostVarsBinding(authored_hosts, host_view)
                else:
                    hostviews = dict(authored_hosts or {})
                    hostviews[self.host] = host_view
                    task_scope["hostvars"] = hostviews
                    if self._standalone_delegated_facts:
                        task_scope["hostvars"] = self._standalone_delegated_hostvars(task_scope, dynamic=False)
                task_scope["__ansiroll_setup_controller_lookups"] = option_scope.get("controller_lookups")
                task_scope.pop("vars", None)
                task_scope["vars"] = _vars_snapshot(task_scope)
                option_contexts["fact_path"] = (task_scope, task_blocks)
            gathered = self.gather_facts(
                play.get("environment"),
                become=bool(play.get("become")),
                become_user=play.get("become_user"),
                fact_schema=play.get("fact_schema"),
                ignore_errors=play.get("ignore_errors"),
                ctx=setup_ctx, when=play.get("gather_when"), no_log=play.get("gather_no_log"),
                gather_timeout=play.get("gather_timeout"),
                setup_options=play.get("gather_setup_options"),
                setup_defaults=play.get("gather_setup_defaults"),
                gather_defaults=play.get("gather_action_defaults"),
                legacy_defaults=play.get("gather_legacy_defaults"),
                option_contexts=option_contexts,
                timeout_template=timeout_template, timeout_vars=timeout_vars,
                blocked_timeout_inputs=blocked_timeout_inputs,
            )
            if not gathered:
                self.failed = True
                self.check_mode = invocation_check_mode
                return
        # Play templates resolve when consumed, after task precedence is applied.
        if controller_files or (vars_files and self.controller_vars_files_fn is not None):
            state = self.controller_vars_files_fn()
            for key in state["missing"]:
                self.vars.pop(key, None)
            for key, values in state["controller_lookups"].items():
                self.vars["__ansiroll_" + key].update(values)
            play_vars = state["vars"]
            active_play_vars = state["names"]
        else:
            play_vars = self._resolve_deferred_vars_files(
                vars_file_play_vars, vars_files, early_files, vars_file_defaults,
                merge_hashes=merge_vars_files, magic=vars_file_magic, ordered=ordered_files is not None,
                deferred_entries=deferred_files)
            active_play_vars = play_vars
        self._replayed_play_vars = play_vars if merge_vars_files else {}
        self._play_var_names = set(active_play_vars)
        self.vars.update(self.template_vars(play_vars, self.ctx(), dynamic=True))
        # Host variables created by include_vars/set_fact/register have higher
        # precedence than play vars and keep it for later plays in the run.
        self.vars.update(self._include_vars_layer)
        self.vars.update(self._set_fact_overrides)
        # Extra-vars have the highest Ansible precedence; play vars must not
        # overwrite values injected via -e.
        self.vars.update(self.extra_vars)
        self._pin_magic_vars(self.vars)
        if self._standalone_delegated_facts:
            self._refresh_standalone_delegated_hostvars()
        try:
            # Play.compile() provides the implicit flush points and wraps them
            # in always sections when force_handlers is supported there.
            self.run_nodes(play.get("tasks", []), {}, self._play_become)
        except TaskFailed as ex:
            if not getattr(ex, "counted", False):
                self._tally("failures")
            self.failed = True
        # Through 2.13, StrategyBase.run() makes one final pass, with failed
        # hosts eligible only under force_handlers.
        if (not _core_at_least(2, 14) and not self.unreachable
                and (not self.failed or play.get("force_handlers"))):
            try:
                self.flush_handlers()
            except TaskFailed as ex:
                if not getattr(ex, "counted", False):
                    self._tally("failures")
                self.failed = True
        self.check_mode = invocation_check_mode

    def run_nodes(self, nodes, overlay, become=False):
        # Each suspended generator resumes after its child sequence. Advancing
        # one at a time keeps dynamic include and block depth off the call stack.
        stack = [self._node_steps(nodes, overlay, become)]
        failure = None
        while stack:
            frame = stack[-1]
            try:
                if failure is None:
                    child = next(frame)
                else:
                    # Resume at the yield so enclosing blocks can handle failure.
                    child = frame.throw(failure)
            except StopIteration:
                stack.pop()
                failure = None
            except TaskFailed as ex:
                stack.pop()
                failure = ex
            else:
                stack.append(child)
                failure = None
        if failure is not None:
            raise failure

    def _node_steps(self, nodes, overlay, become):
        for node in nodes:
            kind = node.get("type")
            if kind == "block":
                yield from self._block_steps(node, overlay, become)
            elif kind == "include":
                yield from self._include_steps(node, overlay, become)
            else:
                self.run_task(node, overlay, become)

    def _when_of(self, node):
        own = node.get("when") or []
        if own[:len(self._inherited_when)] == self._inherited_when:
            return own
        return self._inherited_when + list(own)

    def _include_steps(self, node, overlay, become):
        """Run a compile-time-expanded include_tasks or include_role, once per loop item if looped."""
        base_ctx = self._task_ctx(node, overlay)
        if self._skips_run_once(node, base_ctx):
            return
        name = self.emit_start(node)
        b = bool(node.get("become")) or become
        targets = self.__dict__.setdefault("_include_targets", {})
        tasks = node.get("tasks", [])
        handlers = node.get("handlers") or []
        if node.get("include_id"):
            targets[node["include_id"]] = tasks, handlers
        if node.get("tasks_ref"):
            # A recursive invocation also loads the referenced role's handlers.
            tasks, handlers = targets.get(node["tasks_ref"], (tasks, handlers))

        def include_result(filename):
            if _core_at_least(2, 21):
                # UnifiedTaskResult keeps the dispatch filename off its public result.
                return {"changed": False, "failed": False}
            return {"changed": False, "include": filename}

        def select_body(ctx):
            if "include_selector" not in node:
                return node.get("file"), tasks, handlers

            def inputs_match(inputs, scope=ctx):
                return all(_same_vars_input(_include_input_at(scope, name, path),
                                            value if present else _MISSING_VARS_FILE_INPUT)
                           for name, path, present, value in inputs)

            compile_inputs = node.get("include_compile_inputs")
            extra_inputs = node.get("include_compile_extra_inputs", ())
            if (compile_inputs is not None and inputs_match(compile_inputs)
                    and inputs_match(extra_inputs, self.extra_vars)):
                key = node["compile_selection"]
            elif node.get("include_build_only"):
                raise ValueError("include_tasks selector inputs changed and no alternate task file was bundled")
            else:
                key = _fail_on_undef(self.template(node["include_selector"], ctx, strict=True))
                if "include_parent_selectors" in node:
                    key = [key, *(_fail_on_undef(self.template(source, ctx, strict=True))
                                  for source in node["include_parent_selectors"])]
            filename = key[0] if isinstance(key, list) else key
            variant = next((entry for entry in tasks if entry["include_variant"] == key
                            and inputs_match(entry.get("include_variant_inputs", ()))), None)
            if variant is None:
                raise ValueError("no bundled task file matches %r" % filename)
            body = variant["block"]
            if variant.get("include_id"):
                targets[variant["include_id"]] = body, handlers
            body, body_handlers = targets.get(variant.get("tasks_ref"), (body, handlers))
            return filename, body, body_handlers

        include_no_log = bool(node.get("no_log"))
        apply_flags = {}
        apply_vars = {}
        items, result, ignore = self._resolve_task_loop(node, base_ctx)
        metadata_flags = None
        if items:
            try:
                metadata_flags = self._loop_metadata_flags(node, base_ctx)
            except (jinja2.UndefinedError, TypeError) as ex:
                result = {"failed": True, "changed": False, "msg": str(ex)}
                ignore = self._ignore_before_validation(node)
        elif items is not None:
            result = {"changed": False, "skipped": True, "results": [],
                      "msg": "No items in the list"}
            if _core_at_least(2, 21):
                result["failed"] = False
        if result is None and items is None:
            result, ignore = self._task_gate(node, base_ctx)
            if result is None:
                include_no_log, apply_flags, apply_vars, result = self._prepare_include(node, base_ctx)
                if result is None:
                    try:
                        filename, body, body_handlers = select_body(base_ctx)
                    except Exception as error:
                        result = {"changed": False, "failed": True, "msg": str(error)}
        if result is not None:
            self._store_register(node, result)
            self.emit(node, _status_of(result), result, ignored=ignore, no_log=include_no_log)
            if result.get("skipped"):
                self._tally("skipped")
            elif ignore:
                self._tally("ok")
                self._tally("ignored")
            else:
                raise TaskFailed(name, node, result)
            return
        tally_ok = node.get("tally_include_ok", True)
        looped = items is not None
        invocation_params = node.get("include_params", node.get("vars")) or {}
        selected = []
        results = []
        ignore_loop = False
        failed_items_ignored = True
        legacy_failure = None
        unified_results = _core_at_least(2, 21)
        for i, item in enumerate(items if looped else [None]):
            if not looped:
                result = include_result(filename)
                selected.append((base_ctx, {}, result, item, include_no_log, body, body_handlers, apply_flags, apply_vars))
                break
            try:
                loop_item = self._loop_item(node, items, i, base_ctx, metadata_flags=metadata_flags)
                loop_vars = loop_item.variables()
            except (jinja2.UndefinedError, TypeError) as ex:
                legacy_failure = ({"failed": True, "changed": False, "msg": str(ex)},
                                  self._ignore_before_validation(node))
                break
            ctx = {**base_ctx, **loop_vars}
            blocked, ignored = self._task_gate(node, ctx)
            item_no_log = include_no_log
            item_flags, item_vars = {}, {}
            if blocked is None:
                item_no_log, item_flags, item_vars, blocked = self._prepare_include(node, ctx)
            if blocked is None:
                try:
                    filename, body, body_handlers = select_body(ctx)
                    result = include_result(filename)
                except Exception as error:
                    result = {"changed": False, "failed": True, "msg": str(error)}
            else:
                result = blocked
            if _result_failed(result) and not _core_at_least(2, 19):
                legacy_failure = (result, ignored)
                break
            # Older executors added loop metadata directly to the result before
            # aggregating item status and omitted failed on non-failing items.
            # Unified results keep status separate and report failed explicitly.
            if unified_results:
                result.setdefault("failed", False)
            else:
                result.update(loop_vars)
            stop = False
            if node.get("loop_break_when"):
                break_ctx = dict(ctx)
                if node.get("register"):
                    break_ctx[node["register"]] = _registered_result(node, {**result, **loop_vars})
                try:
                    stop = self.when(node["loop_break_when"], break_ctx, keyword="break_when")
                except ConditionalError as ex:
                    if not unified_results:
                        legacy_failure = ({"failed": True, "changed": False, "msg": str(ex)}, ignored)
                        break
                    result.update(failed=True, break_when_result=str(ex))
                    stop = True
                else:
                    if unified_results:
                        result["break_when_result"] = stop
            ignore_loop = ignore_loop or ignored
            if _result_failed(result):
                failed_items_ignored = failed_items_ignored and ignored
            reported = _LoopItemResult({**result, **loop_vars}, loop_item.extended)
            if not _result_failed(result) and not result.get("skipped"):
                selected.append((ctx, loop_vars, reported, item, item_no_log, body, body_handlers,
                                 item_flags, item_vars))
            results.append((item, result, reported, item_no_log))
            if stop:
                break

        failure = None
        if looped:
            aggregate_no_log = any(hidden for _, _, _, hidden in results)
            if legacy_failure is not None:
                aggregate, ignored = legacy_failure
                aggregate_no_log = aggregate_no_log or include_no_log
                selected.clear()
                status = _status_of(aggregate)
            else:
                failed = any(_result_failed(outcome) for _, outcome, _, _ in results)
                skipped = all(outcome.get("skipped") for _, outcome, _, _ in results)
                aggregate = {"changed": False,
                             "results": [reported for _, _, reported, _ in results]}
                reports_skipped = _core_at_least(2, 11)
                if failed or unified_results:
                    aggregate["failed"] = failed
                if failed:
                    aggregate["msg"] = "One or more items failed"
                elif skipped and reports_skipped:
                    aggregate.update(skipped=True, msg="All items skipped")
                else:
                    aggregate["msg"] = "All items completed"
                # Core 2.10 counts an all-skipped loop even without a register flag.
                status = "skipped" if skipped and not failed else _status_of(aggregate)
                ignored = ignore_loop if unified_results else failed_items_ignored
                if not skipped and reports_skipped and not unified_results:
                    aggregate["skipped"] = False
                for item, outcome, reported, item_no_log in results:
                    item_status = _status_of(outcome)
                    if item_status != "ok":
                        self.emit(node, item_status, reported, item=item, ignored=ignored, is_item=True,
                                  name=name, no_log=item_no_log)
            self._store_register(node, aggregate)
            if status != "ok":
                self.emit(node, status, aggregate, ignored=ignored, name=name, no_log=aggregate_no_log)
            if status == "failed":
                if ignored:
                    self._tally("ok")
                    self._tally("ignored")
                else:
                    failure = TaskFailed(name, node, aggregate)
            elif status == "skipped":
                self._tally("skipped")

        scopes = []
        for ctx, loop_vars, result, item, item_no_log, body, body_handlers, apply_flags, apply_vars in selected:
            body_overlay = {**overlay, **apply_vars} if apply_vars else overlay
            params = self.template_vars(invocation_params, ctx, higher_vars=self.extra_vars,
                                        defer=_core_at_least(2, 19))
            params.update(loop_vars)
            scope = _with_high_vars(body_overlay, params)
            if apply_flags:
                scope[_INCLUDE_APPLY_FLAGS] = {**(overlay.get(_INCLUDE_APPLY_FLAGS) or {}), **apply_flags}
            # Handlers execute later, so retain the expressions as well as
            # the loop values from this invocation.
            include_params = dict(overlay.get(_INCLUDE_PARAMS_KEY) or {})
            include_params.update(invocation_params)
            include_params.update(loop_vars)
            scope[_INCLUDE_PARAMS_KEY] = include_params
            self.emit(node, "ok", result, item=item, is_item=looped, name=name, no_log=item_no_log)
            if not looped:
                self._store_register(node, result)
            if tally_ok:
                self._tally("ok")
            self._add_handlers(body_handlers, scope, b)
            scopes.append((body, scope))
        if looped and status == "ok" and node.get("register"):
            self.emit(node, status, aggregate, ignored=ignored, name=name, no_log=aggregate_no_log)
        if failure is not None:
            if scopes:
                failure.pending_includes = (scopes, b)
            raise failure
        yield from self._included_body_steps(scopes, b)

    def _prepare_include(self, node, ctx):
        no_log, failure = self._resolve_task_no_log(node, ctx)
        authored_flags = node.get("apply_flags") or {}
        authored_vars = node.get("apply_vars") or {}
        if failure is not None or not (authored_flags or authored_vars):
            return no_log, {}, {}, failure
        try:
            apply_ctx = self._check_mode_template_context(ctx)
            role_become = "become" in authored_flags and node.get("action") == "include_role"
            if role_become and node.get("search_path"):
                apply_ctx["ansible_search_path"] = node["search_path"]
            flags = {
                key: self._execution_flag_value(value, apply_ctx if role_become and key == "become" else ctx, keyword=key)
                for key, value in authored_flags.items()
            }
            for key, value in flags.items():
                if isinstance(value, _Omit) or value is _KEYWORD_OMIT:
                    inherited = (node.get("apply_omit_fallback") or {}).get(key)
                    if key == "diff" and inherited is None:
                        inherited = self.diff_mode
                    inherited = self._bound_apply_flag(inherited, ctx)
                    if key == "become":
                        parent = (ctx.get(_INCLUDE_APPLY_FLAGS) or {}).get("become")
                        if isinstance(inherited, _OmittedApplyBecome):
                            inherited = inherited.fallback
                        inherited = _OmittedApplyBecome(inherited, parent)
                    flags[key] = inherited
                elif key == "become" and isinstance(value, str):
                    # Rendered apply values can contain template delimiters as data.
                    flags[key] = _UnsafeText(value)
            applied_vars = _setup_omit(self.template(authored_vars, apply_ctx))
        except Exception as ex:
            return no_log or "no_log" in authored_flags, {}, {}, {
                "failed": True, "changed": False, "msg": str(ex),
            }
        return no_log, flags, applied_vars, None

    def _included_body_steps(self, scopes, become):
        for tasks, scope in scopes:
            yield self._node_steps(tasks, scope, become)

    def _failed_include_steps(self, failure):
        if failure is not None and failure.pending_includes is not None:
            pending = failure.pending_includes
            failure.pending_includes = None
            yield from self._included_body_steps(*pending)

    def _block_steps(self, block, overlay, become):
        scope = dict(overlay)
        # Keep the older compiled block marker readable.
        defer = not block.get("include_apply_scope")
        scope.update(self.template_vars(
            block.get("vars"), self._layered_ctx(self.ctx(overlay), overlay), defer=defer, block_vars=defer))
        # Frames run strictly nested, so the block's conditions stay in force while its children are on the stack.
        inherited = self._inherited_when
        self._inherited_when = self._when_of(block)
        try:
            yield from self._block_body_steps(block, scope, become)
        finally:
            self._inherited_when = inherited

    def _block_body_steps(self, block, scope, become):
        b_become = bool(block.get("become")) or become
        failed_exc = None
        try:
            try:
                yield self._node_steps(block.get("block", []), scope, b_become)
            except TaskFailed as ex:
                if getattr(ex, "ends_play", False):
                    raise
                rescue = block.get("rescue") or []
                if not rescue:
                    raise
                self._tally("rescued")
                # Saved as nonpersistent facts (set_fact level) that outlive
                # the rescue (StrategyBase._process_pending_results).
                failed_task = {**ex.task, "name": ex.args[0]}
                if ex.executed_args is not None:
                    failed_task["args"] = ex.executed_args
                failed_facts = {
                    "ansible_failed_task": failed_task,
                    "ansible_failed_result": ex.result,
                }
                self.vars.update(failed_facts)
                self._set_fact_overrides.update(failed_facts)
                if self.on_rescue is not None:
                    self.on_rescue(failed_task, ex.result, ex.executed_args)
                yield from self._failed_include_steps(ex)
                yield self._node_steps(rescue, scope, b_become)
        except TaskFailed as ex:
            if getattr(ex, "ends_play", False):
                raise
            failed_exc = ex
        if block.get("always"):
            try:
                yield from self._failed_include_steps(failed_exc)
                yield self._node_steps(block["always"], scope, b_become)
            except TaskFailed as ex:
                ex.pending_includes = None
                # If always replaces a pending block/rescue failure, preserve
                # the original count before propagating the new failure.
                if (
                        failed_exc is not None
                        and not getattr(failed_exc, "counted", False)):
                    self._tally("failures")
                    failed_exc.counted = True
                raise
        elif failed_exc is not None:
            # An outer block cannot insert tasks into a completed inner block.
            failed_exc.pending_includes = None
        # `meta: clear_host_errors` (e.g. in the always section) forgives the
        # pending failure; the host still counts as failed once in the recap
        # (it was marked failed before being cleared, like Ansible).
        if failed_exc is not None:
            if self._errors_cleared:
                self._errors_cleared = False
                if not getattr(failed_exc, "counted", False):
                    self._tally("failures")
                    failed_exc.counted = True
            else:
                raise failed_exc

    def _layered_ctx(self, ctx, overlay=None, role_params=None):
        """Re-apply the layers that outrank play/role/block/task vars.

        VariableManager.get_vars order (low -> high): role defaults < host
        vars/facts < play vars < role vars < block/task vars < include_vars
        < set_fact/register < role params < include params < extra vars.
        """
        ctx.pop(_HIGH_VARS_KEY, None)
        ctx.pop(_INCLUDE_PARAMS_KEY, None)
        ctx.update(self._include_vars_layer)
        ctx.update(self._set_fact_overrides)
        ctx.update(role_params or {})
        if overlay:
            ctx.update(overlay.get(_HIGH_VARS_KEY) or {})
        ctx.update(self.extra_vars)
        self._pin_magic_vars(ctx)
        return ctx

    def _resolve_deferred_vars_files(self, play_vars, entries, early_files, defaults, *,
                                     blocked_inputs=None, merge_hashes=False, magic=None, ordered=False,
                                     deferred_entries=(), pre_setup_host_vars=None):
        """Resolve each vars file in order, reusing early matches with unchanged inputs."""
        # During early replay each blocked variable records the member paths
        # that later assignments have definitely replaced.
        before_setup = blocked_inputs is not None
        # Ansible renders these names before merging set_fact and register results, so they cannot see them.
        if before_setup:
            base = {key: self.vars[key] for key in ("__ansiroll_controller_env", "__ansiroll_controller_config")}
        elif ordered:
            base = {**self._vars_file_host_vars, **self._module_fact_layer,
                    **{key: self.vars[key] for key in ("__ansiroll_controller_env", "__ansiroll_controller_config")}}
            if self._module_fact_layer:
                base["ansible_facts"] = {**(base.get("ansible_facts") or {}),
                                         **_normalized_facts(self._module_fact_layer)}
        else:
            base = {key: value for key, value in self.vars.items() if key not in self._set_fact_overrides}
        selected = dict(play_vars)
        selector_base = pre_setup_host_vars if before_setup else base
        selector_vars = _f_combine(defaults, selector_base, selected, recursive=merge_hashes)

        def apply_files(mappings):
            nonlocal selected, selector_vars
            for mapping in mappings:
                if before_setup:
                    _clear_vars_file_blocks(blocked_inputs, mapping, merge_hashes)
                else:
                    selected = _f_combine(selected, mapping, recursive=merge_hashes)
                selector_vars = _f_combine(selector_vars, mapping, recursive=merge_hashes)

        for index, entry in enumerate(entries):
            if isinstance(entry, int):
                entry = deferred_entries[entry]
            if "static_vars" in entry:
                apply_files(entry["static_vars"])
                continue
            ctx = self.ctx(_f_combine(selector_vars, self.extra_vars, magic, recursive=merge_hashes), base={
                "__ansiroll_controller_env": base.get("__ansiroll_controller_env", {}),
                "__ansiroll_controller_config": base.get("__ansiroll_controller_config", {}),
                "__ansiroll_lazy_selector_members": True,
                "__ansiroll_vars_file_selector": ordered,
            }, standalone_startup=True)
            if not before_setup and index in early_files:
                inputs, mappings = early_files[index]
                if all(_same_vars_input(ctx.get(key, _MISSING_VARS_FILE_INPUT), value)
                       for key, value in inputs.items()):
                    apply_files(mappings)
                    continue
            item = entry["names"][0] if len(entry["names"]) == 1 else entry["names"]
            inputs = {}
            if blocked_inputs:
                selector_blocks = dict(blocked_inputs)
                for layer in (self.extra_vars, magic or {}):
                    _clear_vars_file_blocks(selector_blocks, layer, merge_hashes)
            else:
                selector_blocks = {}
            for raw in entry["names"]:
                checked = entry.get("controller_candidates", {}).get(raw)
                paths = {(key, tuple(path)) for key, path in checked["paths"]} if checked else set()
                reuse_checked = checked and not _vars_file_reads_blocked(selector_blocks, paths) and all(
                    _same_vars_input(_vars_input_at(ctx, key, path), _vars_input_at(checked["inputs"], key, path))
                    for key, path in paths
                )
                if checked and checked.get("controller_only") and not reuse_checked:
                    plugins = checked.get("jinja_plugins")
                    if not plugins or any(name not in getattr(self.templater.env, kind)
                                          for kind, names in plugins.items() for name in names):
                        if before_setup:
                            break
                        raise VarsFilesError("vars_files item %r uses a controller-only selector with changed inputs; "
                                             "recompile with the current selector values" % (item,))
                if before_setup:
                    if reuse_checked:
                        dependencies = {key: ctx.get(key, _MISSING_VARS_FILE_INPUT) for key, _ in paths}
                    else:
                        dependencies = self._pre_setup_template_inputs(raw, ctx, selector=True, paths=paths)
                    if dependencies is None or _vars_file_reads_blocked(selector_blocks, paths):
                        # A selector we cannot evaluate here may still change inputs to setup.
                        for mappings in entry["files"].values():
                            if isinstance(mappings, list):
                                for mapping in mappings:
                                    blocked_inputs.update(dict.fromkeys(mapping, frozenset()))
                        break
                    inputs.update(dependencies)
                try:
                    name = checked["name"] if reuse_checked else _fail_on_undef(self.template(raw, ctx))
                except jinja2.UndefinedError as ex:
                    if before_setup:
                        break
                    if self.vars.get("module_setup") or self._facts_gathered:
                        raise VarsFilesError("an undefined variable was found when attempting to template the "
                                             "vars_files item %r: %s" % (item, ex))
                    sys.stderr.write("[WARNING]: skipping vars_files item %r due to an undefined variable\n"
                                     % (item,))
                    break
                except Exception as ex:
                    if before_setup:
                        break
                    raise VarsFilesError("error templating the vars_files item %r: %s" % (item, ex))
                if not isinstance(name, str):
                    continue
                if name.startswith(os.path.sep):
                    candidates = [name]
                elif name.startswith("~/") and entry.get("controller_home"):
                    candidates = [os.path.join(entry["controller_home"], name[2:])]
                else:
                    candidates = []
                    for d in entry["dirs"]:
                        if entry.get("subdir") and (not _core_at_least(2, 21)
                                                    or name.split("/")[0] != entry["subdir"]):
                            candidates.append(os.path.join(d, entry["subdir"], name))
                        candidates.append(os.path.join(d, name))
                checked_paths = entry.get("checked_paths", {})
                if name in checked_paths:
                    path = checked_paths[name]
                    if path is None:
                        continue
                    data = entry["files"][path]
                else:
                    pattern = entry.get("glob_patterns", {}).get(raw)
                    covered = raw not in entry.get("unmodeled", ()) and (
                        pattern is None or _vars_file_glob_covers(pattern, name))
                    data = None
                    if ".." not in name.split(os.path.sep) or not entry.get("glob_patterns"):
                        for candidate in map(os.path.normpath, candidates):
                            if candidate in entry["files"]:
                                data = entry["files"][candidate]
                                break
                            if not covered:
                                break
                    else:
                        covered = False
                    if data is None and not covered:
                        if before_setup:
                            break
                        raise VarsFilesError("vars_files item %r selected a path that was not bundled; "
                                             "make its selector resolvable at compile time" % (item,))
                if data is not None:
                    if isinstance(data, dict):
                        if before_setup:
                            break
                        raise VarsFilesError(data["__ansiroll_vars_file_error__"], data.get("rc", 1))
                    apply_files(data)
                    if before_setup:
                        early_files[index] = (inputs, data)
                    break
            else:
                if before_setup:
                    continue
                # Before 2.15, get_vars defaulted to include_delegate_to=True, which made a missing file fatal.
                if not _core_at_least(2, 15):
                    raise VarsFilesError("vars file %s was not found" % (item,))
                # Ansible skips such an entry silently, but here the file may exist yet not have been bundled.
                sys.stderr.write("[WARNING]: no file bundled at compile time matches vars_files item %r\n"
                                 % (item,))
        return selector_vars if before_setup else selected

    def _pre_setup_template_inputs(self, source, ctx, *, selector=False, paths=None, setup_lookups=False,
                                   mapping_shape=False, blocked_inputs=()):
        legacy_setup = _LEGACY_SETUP_TEMPLATE in ctx
        setup_vars = ((ctx.keys() | set(blocked_inputs)) - _VARS_SNAPSHOT_EXCLUDED
                      if legacy_setup and setup_lookups else None)
        inputs = {}
        pending = [(source, (), None, ())]
        seen = set()
        while pending:
            source, remaining, origin, ancestors = pending.pop()
            if _selector_projection_cycle(origin, remaining, ancestors):
                return None
            ancestors = (*ancestors, (origin, remaining))
            try:
                env = self.templater.env
                if legacy_setup:
                    source, env = _legacy_setup_template_parts(source, env)
                    if not _has_template_delimiter(source, env):
                        continue
                expression = env.parse(source)
            except jinja2.TemplateSyntaxError:
                return None
            analysis = _selector_scope(expression, ctx)
            # A direct reference only needs the mapping itself at this
            # stage. Keys that survive the defaults merge are checked later.
            nodes = jinja2.nodes
            body = expression.body
            direct_mapping = (mapping_shape and len(body) == 1 and isinstance(body[0], nodes.Output)
                              and len(body[0].nodes) == 1
                              and isinstance(body[0].nodes[0], (nodes.Name, nodes.Getattr, nodes.Getitem)))
            unknown_setup_vars = set() if setup_vars is not None else None
            tracked_setup_calls = set() if setup_vars is not None else None
            projections = _selector_input_paths(
                expression, remaining, ctx, unknown_lookup=unknown_setup_vars, resolve_aliases=True,
                analysis=analysis, legacy_setup_vars=setup_vars, tracked_setup_calls=tracked_setup_calls,
            )
            if tracked_setup_calls is not None:
                # Validate only the mapping calls whose reads the projection
                # actually accounted for, before reading any scoped inputs.
                projections = list(projections)
                if unknown_setup_vars:
                    return None
            for call in analysis[2]:
                if tracked_setup_calls is not None and id(call) in tracked_setup_calls:
                    continue
                method = call.node
                if isinstance(method, jinja2.nodes.Getattr) and method.attr in _GATHER_STRING_METHODS:
                    continue
                if selector and _is_literal_vars_lookup(call):
                    continue
                if (legacy_setup and isinstance(method, nodes.Name) and method.name in ("lookup", "query", "q")
                        and call.args and isinstance(call.args[0], nodes.Const)
                        and isinstance(call.args[0].value, str)):
                    name = call.args[0].value
                    if not _legacy_setup_supports_lookup(name):
                        # Baked plugins can read arbitrary entries in their variable scope.
                        if name not in self.templater._lookup_sources:
                            # The renderer rejects this lookup if execution reaches it.
                            continue
                    elif not _setup_builtin_lookup(name) and not (call.dyn_args or call.dyn_kwargs):
                        if name.rsplit(".", 1)[-1] != "vars" or _is_literal_vars_lookup(call):
                            continue
                if (setup_lookups and isinstance(method, jinja2.nodes.Name) and method.name in ("lookup", "query", "q")
                        and call.args and all(isinstance(arg, jinja2.nodes.Const) and isinstance(arg.value, str)
                                              for arg in call.args)
                        and _setup_builtin_lookup(call.args[0].value)
                        and not (call.dyn_args or call.dyn_kwargs)):
                    continue
                return None
            for name, path in projections:
                if paths is not None:
                    paths.add((name, path))
                if (name, path) in seen:
                    continue
                seen.add((name, path))
                if name not in ctx:
                    inputs[name] = _MISSING_VARS_FILE_INPUT
                    continue
                value = ctx[name]
                unsafe_scalar = (
                    isinstance(value, dict) and value.keys() == {"__ansiroll_unsafe__"}
                    and isinstance(value["__ansiroll_unsafe__"], str)
                )
                container = (selector or path) and isinstance(value, (dict, list, tuple))
                if not (unsafe_scalar or container or isinstance(value, (str, int, float, bool, type(None)))):
                    return None
                inputs[name] = value
                pending.extend((alias, suffix, (name, location), ancestors)
                               for alias, suffix, location in _selector_template_sources(
                                   value, path, include_members=not direct_mapping, legacy_setup=legacy_setup))
        return inputs

    def _task_ctx(self, task, overlay):
        # Precedence (low -> high): role defaults < host vars/facts/play vars
        # < role vars < block vars < task vars < include_vars < set_fact/
        # register < role params < include params < extra vars < loop item.
        ctx = {}
        role_defaults = task.get("role_defaults") or {}
        role_vars = task.get("role_vars") or {}
        ctx.update(role_defaults)
        ctx.update(self._task_host_vars())
        ctx.update(role_vars)
        ctx.update(overlay)
        higher_vars = self._layered_ctx({}, overlay, task.get("role_params"))
        if task.get("type") == "include":
            higher_vars.update(task.get("include_params", task.get("vars")) or {})
            higher_vars.update(self.extra_vars)
        higher_vars.update(task.get("role_magic") or {})
        self._pin_magic_vars(higher_vars)
        if task.get("special") == "set_fact" and _legacy_templating():
            # Legacy Core adds the omit token after merging task variables.
            higher_vars["omit"] = self._legacy_omit_token
        ctx.pop(_HIGH_VARS_KEY, None)
        ctx.pop(_INCLUDE_PARAMS_KEY, None)
        task_vars = {key: value for key, value in (task.get("vars") or {}).items()
                     if key not in higher_vars}
        # A loop expression can use task vars, and later uses can see the
        # loop bindings. Keep templates live until they are actually read.
        looped = task.get("type") != "include" and task.get("loop") is not None
        # Inherited lookups can be reached through aliases in task vars.
        mixed_lookup = self.templater._contains_mixed_lookup(
            {**ctx, **higher_vars}, task_vars, (role_defaults, role_vars))
        delegated_template = task.get("delegate_to") and task.get("special") == "template"
        block_template = delegated_template and any(_is_deferred_block_var(value) for value in ctx.values())
        lazy_template_vars = delegated_template and self.delegate_fn is not None and _core_at_least(2, 19)
        # Keep child aliases lazy when an include parameter still needs the
        # complete child context, including the native check-mode omit value.
        include_aliases = bool(task_vars) and any(
            isinstance(value, _TaskVarTemplate) or isinstance(value, (_LazyTplDict, _LazyTplList)) and value._dynamic
            for value in (higher_vars.get(name) for name in overlay.get(_INCLUDE_PARAMS_KEY, ()))
        )
        keyword_aliases = (bool(task_vars) and _core_at_least(2, 19)
                           and (_looks_templated(task.get("check_mode")) or _looks_templated(task.get("diff"))))
        ctx.update(self.template_vars(task_vars, ctx, higher_vars=higher_vars,
                                      defer=looped or mixed_lookup or block_template
                                      or lazy_template_vars or include_aliases or keyword_aliases
                                      or task.get("_missing_literal_unarchive_source")))
        ctx.update(higher_vars)
        if "include_selector_inputs" in task and self.vars.get("__ansiroll_controller_config", {}).get(
                "DEFAULT_HASH_BEHAVIOUR") == "merge":
            inputs = set(task["include_selector_inputs"])
            host = self._task_host_vars()
            for key in inputs & (self._replayed_play_vars.keys() | self.extra_vars.keys()):
                host.pop(key, None)
                if key in self._vars_file_host_vars:
                    host[key] = self._vars_file_host_vars[key]
            layers = (role_defaults, host, self._replayed_play_vars, role_vars, overlay, task.get("vars") or {},
                      self._include_vars_layer, self._set_fact_overrides, task.get("role_params") or {},
                      overlay.get(_HIGH_VARS_KEY) or {}, self.extra_vars)
            raw = [{key: mapping[key]._raw if isinstance(mapping[key], _LazyTplDict) else mapping[key]
                    for key in inputs & mapping.keys()} for mapping in layers]
            merged = _f_combine(*raw, recursive=True)
            ctx.update(self.template_vars(merged, ctx, dynamic=True))
        ctx.setdefault("omit", _OMIT)
        if task.get("search_dirs"):
            ctx["__ansiroll_search_dirs"] = task["search_dirs"]
        if task.get("search_path"):
            ctx.setdefault("ansible_search_path", task["search_path"])
        hostvars = ctx.get("hostvars")
        # The controller snapshot predates include_vars/set_fact/register
        # changes made by this long-lived agent. Refresh this host's entry
        # for every task while preserving other hosts from the snapshot.
        hostvars, current = self._hostvars_for_scope(hostvars, ctx)
        inventory_order = tuple(current)
        host_task_bindings = {}
        for key, value in ctx.items():
            if key in ("hostvars", "vars", _INCLUDE_APPLY_FLAGS):
                continue
            if isinstance(value, (_PlayVarTemplate, _TaskVarTemplate)) or (
                    isinstance(value, (_LazyTplDict, _LazyTplList)) and value._dynamic):
                if (mixed_lookup or block_template or lazy_template_vars) and key in task_vars:
                    host_task_bindings[key] = value
                # An alias can refer back to the host value it shadows.
                if key in self._initial_host_vars:
                    current.setdefault(key, self._initial_host_vars[key])
                if key in self._module_fact_layer:
                    current[key] = self._module_fact_layer[key]
                continue
            current[key] = value
        if host_task_bindings:
            current = _TaskHostVars(current, host_task_bindings, tuple(dict.fromkeys((*inventory_order, *ctx))))
        self._set_hostvars_for_scope(ctx, hostvars, current)
        if mixed_lookup:
            ctx[_DEFER_LOOKUP_NAMES] = True
        loop_snapshot = looped and bool(task_vars)
        play_magic = loop_snapshot and any(isinstance(value, _PlayVarTemplate) for value in ctx.values())
        block_snapshot = any(_is_deferred_block_var(value) for value in ctx.values())
        if "vars" not in ctx or play_magic or block_snapshot:
            snapshot = _vars_snapshot(ctx)
            ctx["vars"] = _LoopVarsSnapshot(snapshot) if (loop_snapshot or block_snapshot) else snapshot
        return ctx

    def run_task(self, task, overlay, become=False):
        if not self.profile:
            return self._run_task(task, overlay, become)
        started = time.monotonic()
        try:
            return self._run_task(task, overlay, become)
        finally:
            elapsed = time.monotonic() - started
            key = (task.get("runtime_id") or task.get("uuid") or "",
                   task.get("name") or "", task.get("action") or "")
            total = self.task_wall_totals.setdefault(key, {
                "name": task.get("name"),
                "action": task.get("action"),
                "count": 0,
                "total": 0.0,
                "max": 0.0,
            })
            total["count"] += 1
            total["total"] += elapsed
            total["max"] = max(total["max"], elapsed)

    def _skips_run_once(self, task, ctx):
        run_once = task.get("run_once")
        if not self.skip_run_once or run_once is None:
            return False
        try:
            return _boolean(self.template(run_once, ctx))
        except Exception:
            # Normal task execution will report invalid templating.
            return False

    def _run_task(self, task, overlay, become=False):
        self._executed_task_args = None
        special = task.get("special")
        if special in ("meta_flush_handlers", "meta_clear_host_errors"):
            conditions = self._when_of(task)
            if conditions:
                try:
                    if not self.when(conditions, self._task_ctx(task, overlay)):
                        return
                except ConditionalError as ex:
                    result = {"failed": True, "changed": False, "msg": str(ex)}
                    name = self.emit_start(task)
                    self.emit(task, "failed", result)
                    raise TaskFailed(name, task, result)
            if special == "meta_flush_handlers":
                self.emit_start(task)
                inherited = self._inherited_when
                self._inherited_when = []
                try:
                    self.flush_handlers()
                finally:
                    self._inherited_when = inherited
            else:
                self._errors_cleared = True
            return
        effective_become = bool(task.get("become")) or become
        base_ctx = self._task_ctx(task, overlay)
        if self._skips_run_once(task, base_ctx):
            # Linear emits no skipped event for hosts outside run_once.
            return
        name = self.emit_start(task)

        notifications = []
        no_log = bool(task.get("no_log"))
        loop_failed = None
        rescue_overrides = ([] if self.on_rescue_overrides is not None
                            and task["action"].rsplit(".", 1)[-1] == "set_fact" else None)
        if task.get("loop") is not None:
            items, res, ignore = self._resolve_task_loop(task, base_ctx)
            if res is None:
                try:
                    res, ignore, loop_failed = self._run_loop(
                        task, items, base_ctx, effective_become, notifications, rescue_overrides=rescue_overrides
                    )
                except TaskFailed:
                    raise
                except Exception as ex:
                    res = {"failed": True, "changed": False, "msg": str(ex)}
                    ignore = self._ignore_before_validation(task)
            no_log = res.pop("_ansiroll_no_log", no_log)
        else:
            res, ignore = self._task_gate(task, base_ctx)
            if res is None:
                res, fact_host, fact_host_present = self._exec_notifying_task(
                    task, base_ctx, effective_become, notifications)
                no_log = res.pop("_ansiroll_no_log", no_log)
                if fact_host is None or not (_result_failed(res) or res.get("unreachable")):
                    self._absorb_facts(task, res, fact_host,
                                       rescue_overrides=rescue_overrides if no_log else None, no_log=no_log,
                                       fact_host_present=fact_host_present)
        ignore_unreachable = res.pop("_ansiroll_ignore_unreachable", False)
        if task.get("register"):
            res.setdefault("failed", False)
            res.setdefault("changed", False)
            self._store_register(task, res)

        tally_changed = res.pop("_ansiroll_tally_changed", res.get("changed", False))
        status = _status_of(res, failed=loop_failed)
        if res.get("changed") and status not in ("failed", "unreachable"):
            self._queue_notify(notifications)
        if rescue_overrides:
            if status not in ("ok", "changed"):
                # Public item facts are visible even when a later item fails.
                rescue_overrides = [write for write in rescue_overrides if not write[1]]
            if rescue_overrides:
                self.on_rescue_overrides(rescue_overrides)
        if status == "unreachable" and task.get("loop") is None:
            ignore_unreachable = self._ignores_unreachable(task, base_ctx)
        self.emit(task, status, res, ignored=ignore, no_log=no_log)

        if status == "unreachable":
            if not ignore_unreachable:
                self._tally("unreachable")
                self.unreachable = True
                raise HostUnreachable(task.get("name"), task, res)
            if _core_at_least(2, 14):
                self._tally("ok")
                self._tally("ignored")
            else:
                self._tally("skipped")
                self._tally("unreachable")
        elif status == "failed":
            if ignore:
                self._tally("changed" if tally_changed else "ok")
                self._tally("ignored")
            else:
                # Aggregate loop failures retain the task-level args.
                executed_args = self._executed_task_args if task.get("loop") is None else None
                if executed_args is not None and not _core_at_least(2, 19):
                    try:
                        _fail_on_undef(executed_args)
                    except jinja2.UndefinedError:
                        # Legacy Core retains the authored args when validation fails.
                        executed_args = None
                raise TaskFailed(name, task, dict(res), executed_args=executed_args)
        elif res.get("skipped"):
            self._tally("skipped")
        else:
            self._tally("changed" if res.get("changed") else "ok")

    def _conditional_skip(self):
        return _ExecutorResult({"changed": False, "skipped": True,
                                "skip_reason": "Conditional result was False"}, ("skip_reason",))

    def _ignores_unreachable(self, task, ctx):
        value = task.get("ignore_unreachable", False)
        return _to_bool(self.template(value, ctx) if isinstance(value, (str, dict)) else value)

    def _ignore_before_validation(self, task):
        ignore = task.get("ignore_errors")
        # Older executors pass through the inherited keyword on a validation
        # error. In 2.21+ only a literal bool can take effect this early.
        return ignore is True if _core_at_least(2, 21) else bool(ignore)

    def _task_gate(self, task, ctx):
        """Evaluate the task condition, then resolve its ignore_errors keyword."""
        ignore = task.get("ignore_errors")
        try:
            if not self.when(self._when_of(task), ctx):
                return self._conditional_skip(), self._ignore_before_validation(task)
        except ConditionalError as ex:
            result = {"failed": True, "changed": False, "msg": str(ex)}
            return result, self._ignore_before_validation(task)
        if ignore is None or isinstance(ignore, bool):
            return None, bool(ignore)
        try:
            value = _fail_on_undef(self.template(ignore, ctx))
            if isinstance(value, _Omit):
                value = task.get("ignore_errors_on_omit", False)
                if not _core_at_least(2, 19):
                    # These executors restore context and skip boolean validation.
                    return None, bool(value)
        except jinja2.UndefinedError as ex:
            detail = str(ex)
        except Exception as ex:
            detail = "Error rendering template: %s" % ex
        else:
            try:
                return None, _boolean(value, strict=True)
            except TypeError:
                detail = "The value %r could not be converted to 'bool'." % value
        if _core_at_least(2, 19):
            message = "Task failed: Error processing keyword 'ignore_errors': " + detail
        else:
            message = "The field 'ignore_errors' has an invalid value: " + detail
        result = {"failed": True, "changed": False, "msg": message}
        return result, self._ignore_before_validation(task)

    def _loop_item_vars(self, task, items, i, ctx=None, *, metadata_flags=None):
        return self._loop_item(task, items, i, ctx, metadata_flags=metadata_flags).variables()

    def _loop_var_name(self, task, ctx):
        loop_var = task.get("loop_var") or "item"
        if "{{" in loop_var and ctx is not None:
            loop_var = _as_text(self.template(loop_var, ctx))
        return loop_var

    def _loop_item(self, task, items, i, ctx, *, metadata_flags, loop_var=None):
        if loop_var is None:
            loop_var = self._loop_var_name(task, ctx)
        loop_info = None
        extended, allitems = metadata_flags or self._loop_metadata_flags(task, ctx)
        if extended:
            n = len(items)
            loop_info = {
                "index": i + 1, "index0": i,
                "first": i == 0, "last": i == n - 1,
                "length": n,
                "revindex": n - i, "revindex0": n - i - 1,
            }
            if i > 0:
                loop_info["previtem"] = items[i - 1]
            if i < n - 1:
                loop_info["nextitem"] = items[i + 1]
            if allitems:
                loop_info["allitems"] = items
        return _LoopItem(loop_var, items[i], task.get("index_var"), i, loop_info)

    def _loop_control_bool(self, task, key, default, ctx):
        value = _fail_on_undef(self.template(task.get(key, default), ctx or {}))
        return default if value is None or isinstance(value, _Omit) else _boolean(value, strict=True)

    def _loop_metadata_flags(self, task, ctx):
        return (self._loop_control_bool(task, "loop_extended", False, ctx),
                self._loop_control_bool(task, "loop_extended_allitems", True, ctx))

    def _resolve_loop_index_var(self, source, ctx):
        try:
            name = _fail_on_undef(self.template(source, self._loop_control_template_context(ctx), strict=True))
        except jinja2.UndefinedError as ex:
            if _core_at_least(2, 19):
                raise ValueError("Error processing keyword 'index_var': %s" % ex)
            raise
        if name is None or not _core_at_least(2, 14):
            return name
        if (isinstance(name, _Omit) or name is _KEYWORD_OMIT
                or (not _core_at_least(2, 19) and name == self._legacy_omit_token)):
            return None
        if not _core_at_least(2, 15):
            return name
        if not isinstance(name, str):
            if _core_at_least(2, 19) and isinstance(name, range):
                raise ValueError("Error processing keyword 'index_var': Type 'range' is unsupported for variable storage.")
            name = str(_setup_omit(name) if _core_at_least(2, 19) else name)
        if _core_at_least(2, 21) and (
            name in {"true", "false", "none", "True", "False", "None", "not"}
            or not re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]*", name)
        ):
            raise ValueError("Invalid 'index_var': Invalid variable name %r." % name)
        return name

    def _loop_control_template_context(self, ctx):
        ctx = self._check_mode_template_context(ctx)
        ctx[_LOOP_CONTROL_TEMPLATE] = True
        return ctx

    def _run_loop(self, task, items, base_ctx, become=False, notifications=None, *, rescue_overrides=None):
        agg = {"changed": False, "failed": False, "msg": "All items completed"}
        item_results = []
        all_items_skipped = True
        ignore_loop = False
        failed_items_ignored = True
        loop_task = task
        if items and task.get("index_var") is not None:
            loop_task = dict(task, index_var=self._resolve_loop_index_var(task["index_var"], base_ctx))
        loop_var = self._loop_var_name(task, base_ctx) if items else None
        index_var = loop_task.get("index_var") if items else None
        if index_var and _core_at_least(2, 21) and self.on_warning and not task.get("no_log"):
            if index_var in base_ctx:
                conflict = "already in use"
            elif index_var in ("ansible_index_var", "ansible_loop", "ansible_loop_var"):
                conflict = "reserved"
            elif index_var == loop_var:
                conflict = "used more than once"
            else:
                conflict = None
            if conflict:
                self.on_warning("The variable %r is %s. Set loop_control.index_var to a different name."
                                % (index_var, conflict))
        metadata_flags = self._loop_metadata_flags(task, base_ctx) if items else None
        label_source = task.get("loop_label")
        modern_labels = _core_at_least(2, 21)
        commits_delegated_facts = task.get("delegate_to") and (
            task.get("action", "").rsplit(".", 1)[-1] == "set_fact"
        )
        pending_facts = []
        loop_succeeded = False
        legacy_label_failed = False
        aggregate_no_log = False
        try:
            for i, it in enumerate(items):
                fact_host = None
                fact_host_present = None
                ctx = dict(base_ctx)
                loop_item = self._loop_item(
                    loop_task, items, i, base_ctx, metadata_flags=metadata_flags, loop_var=loop_var
                )
                loop_vars = loop_item.variables()
                ctx.update(loop_vars)
                if i > 0 and task.get("loop_pause"):
                    time.sleep(float(self.template(task["loop_pause"], ctx) or 0))
                res, ignore = self._task_gate(task, ctx)
                no_log = bool(task.get("no_log"))
                if res is None:
                    res, fact_host, fact_host_present = self._exec_notifying_task(task, ctx, become, notifications)
                    no_log = res.pop("_ansiroll_no_log", no_log)
                    if fact_host is None:
                        if commits_delegated_facts:
                            pending_facts.append((None, dict(res), no_log, None))
                        else:
                            self._absorb_facts(task, res, rescue_overrides=rescue_overrides, no_log=no_log)
                    facts = res.get("ansible_facts") if fact_host is None else None
                    if isinstance(facts, _IncludedVars):
                        base_ctx.update({key: self.vars[key] for key in facts})
                    elif isinstance(facts, dict):
                        action = (task.get("action") or "").rsplit(".", 1)[-1]
                        base_ctx.update(facts if action == "set_fact" else self._visible_module_facts(facts))
                        if commits_delegated_facts and action == "set_fact":
                            cached = base_ctx.setdefault("ansible_facts", {})
                            if res.get("_ansible_facts_cacheable"):
                                base_ctx["ansible_facts"] = {
                                    **(cached if isinstance(cached, dict) else {}),
                                    **_normalized_facts(facts, preserve_local=True),
                                }
                aggregate_no_log = aggregate_no_log or no_log
                loop_label = (loop_vars[loop_var] if label_source is None and loop_var == index_var else _NO_LOOP_LABEL)
                if label_source is not None:
                    label_ctx = self._loop_control_template_context(ctx)
                    if task.get("register"):
                        label_ctx[task["register"]] = _loop_item_result(res, loop_item)
                    try:
                        loop_label = _fail_on_undef(self.template(
                            label_source, label_ctx, strict=modern_labels, comment_only=True
                        ))
                        if modern_labels and (isinstance(loop_label, _Omit) or loop_label is _KEYWORD_OMIT):
                            raise ValueError("A template was resolved to an Omit scalar.")
                        if _core_at_least(2, 19):
                            loop_label = _setup_omit(loop_label)
                        if not modern_labels:
                            res["_ansible_item_label"] = loop_label
                    except Exception as ex:
                        if modern_labels:
                            loop_label = loop_vars[loop_var]
                            message = "Failed to template loop_control label: %s" % ex
                            warnings = res.get("warnings")
                            res["warnings"] = (warnings if isinstance(warnings, list) else []) + [message]
                            diagnostics = getattr(res, "callback_diagnostics", None)
                            if diagnostics and diagnostics.get("warnings"):
                                res.callback_diagnostics = dict(
                                    diagnostics, warnings=[*diagnostics["warnings"], {"event": {"msg": message}}],
                                )
                            agg.setdefault("warnings", []).append(message)
                            if not no_log:
                                self.on_warning(message)
                        elif isinstance(ex, jinja2.UndefinedError) and not isinstance(ex, _CapturedTemplateError):
                            if not isinstance(res, _ExecutorResult):
                                res = _ExecutorResult(res)
                            res.set_executor_field("failed", True)
                            res.set_executor_field("msg", "Failed to template loop_control.label: %s" % ex)
                            legacy_label_failed = True
                            agg["failed"] = True
                            failed_items_ignored = failed_items_ignored and ignore
                        else:
                            raise
                stop = False
                bw = task.get("loop_break_when")
                if bw:
                    bctx = dict(ctx)
                    if task.get("register"):
                        bctx[task["register"]] = _registered_result(task, _loop_item_result(res, loop_item))
                    try:
                        stop = self.when(bw, bctx, keyword="break_when")
                    except ConditionalError as ex:
                        if not _core_at_least(2, 21):
                            # Older executors emitted the item before evaluating
                            # break_when, then returned the task-level error.
                            self.emit(task, _status_of(res), res, item=it,
                                      ignored=ignore, is_item=True, no_log=no_log, loop_item=loop_item,
                                      loop_label=loop_label)
                            return {"failed": True, "changed": False, "msg": str(ex),
                                    "_ansiroll_no_log": aggregate_no_log}, ignore, True
                        res["failed"] = True
                        if not isinstance(res, _ExecutorResult):
                            res = _ExecutorResult(res)
                        message = str(ex)
                        res.set_executor_field("break_when_result", message)
                        res.callback_diagnostics = dict(
                            res.callback_diagnostics or {}, exception={"event": {"msg": message}},
                        )
                        stop = True
                    else:
                        if _core_at_least(2, 21):
                            if not isinstance(res, _ExecutorResult):
                                res = _ExecutorResult(res)
                            res.set_executor_field("break_when_result", stop)
                tally_changed = res.pop(
                    "_ansiroll_tally_changed", res.get("changed", False)
                )
                item_results.append((res, loop_item))
                all_items_skipped = all_items_skipped and res.get("skipped", False)
                agg["changed"] = agg["changed"] or res.get("changed", False)
                if tally_changed:
                    agg["_ansiroll_tally_changed"] = True
                if _result_failed(res):
                    agg["failed"] = True
                    failed_items_ignored = failed_items_ignored and ignore
                if res.get("unreachable"):
                    agg["unreachable"] = True
                    ignored = self._ignores_unreachable(task, ctx)
                    if _core_at_least(2, 21):
                        agg["_ansiroll_ignore_unreachable"] = agg.get("_ansiroll_ignore_unreachable", False) or ignored
                    else:
                        agg["_ansiroll_ignore_unreachable"] = agg.get("_ansiroll_ignore_unreachable", True) and ignored
                ignore_loop = ignore_loop or ignore
                if fact_host is not None:
                    pending_facts.append((fact_host, res, no_log, fact_host_present))
                self.emit(task, _status_of(res), res, item=it, ignored=ignore, is_item=True, no_log=no_log,
                          loop_item=loop_item, loop_label=loop_label)
                if stop:
                    break
            loop_failed = agg["failed"]
            if legacy_label_failed:
                # Core exposes the raw failure fields but uses a nested
                # failed_when_result, when present, for the task outcome.
                decisions = [result["failed_when_result"] for result, _ in item_results
                             if "failed_when_result" in result]
                if decisions:
                    loop_failed = any(decisions)
            loop_succeeded = not (loop_failed or agg.get("unreachable"))
        finally:
            self._commit_loop_facts(task, pending_facts, loop_succeeded, rescue_overrides)
        # Export bindings for registration and rescue after fact processing.
        # Accounting above uses the raw result, independent of binding names.
        agg["results"] = [_loop_item_result(result, loop_item) for result, loop_item in item_results]
        if not items:
            agg["skipped"] = True
            agg["msg"] = "No items in the list"
        elif all_items_skipped:
            agg["skipped"] = True
            agg["msg"] = "All items skipped"
        elif agg["failed"]:
            agg["msg"] = "One or more items failed"
        elif agg.get("unreachable"):
            agg["msg"] = "One or more items were unreachable"
        if items:
            agg["_ansiroll_no_log"] = aggregate_no_log
        return agg, ignore_loop if modern_labels else failed_items_ignored, loop_failed

    def _commit_loop_facts(self, task, pending_facts, loop_succeeded, rescue_overrides):
        def absorb(allow_delegation, rescue, *, staging=False):
            for fact_host, result, no_log, fact_host_present in pending_facts:
                if fact_host is None or allow_delegation:
                    # Preserve the first validated target. Later items can
                    # resolve aliases against writes already staged.
                    if self._standalone_delegated_facts:
                        fact_host = self._delegated_fact_host(fact_host)
                    self._absorb_facts(task, dict(result) if staging else result, fact_host,
                                       rescue_overrides=rescue, no_log=no_log, fact_host_present=fact_host_present)

        if (not loop_succeeded or self._standalone_delegated_facts is None
                or not any(host in _LOCALHOST_NAMES for host, _, _, _ in pending_facts)):
            absorb(loop_succeeded, rescue_overrides)
            return

        # A later loopback lookup can fail while evaluating the authored
        # hostvars view. Resolve it against the staged writes and publish the
        # resulting state only after the entire delegated batch succeeds.
        live_vars = self.vars
        live_overrides = self._set_fact_overrides
        live_state = self._standalone_host_state
        live_namespace_overrides = self._delegated_ansible_facts_overrides
        live_delegated = self._standalone_delegated_facts
        staged_vars = live_vars.copy()
        staged_overrides = live_overrides.copy()
        namespace = live_vars.get("ansible_facts")
        if isinstance(namespace, dict) and any(
            result.get("_ansible_facts_cacheable") and (
                host is None or host == self.host or self.host in _LOCALHOST_NAMES and host in _LOCALHOST_NAMES
            ) for host, result, _, _ in pending_facts
        ):
            if type(namespace) is _LazyTplDict:
                staged_vars["ansible_facts"] = _container_snapshot(namespace, inventory=False)
            else:
                staged_vars["ansible_facts"] = dict(dict.items(namespace))
            if live_overrides.get("ansible_facts") is namespace:
                staged_overrides["ansible_facts"] = staged_vars["ansible_facts"]
        staged_state = live_state.copy() if live_state is not None else None
        staged_namespace_overrides = live_namespace_overrides.copy()
        staged_rescue = [] if rescue_overrides is not None else None
        self.vars = staged_vars
        self._set_fact_overrides = staged_overrides
        self._standalone_host_state = staged_state
        self._delegated_ansible_facts_overrides = staged_namespace_overrides
        try:
            try:
                absorb(True, staged_rescue, staging=True)
            finally:
                self.vars = live_vars
                self._set_fact_overrides = live_overrides
                self._standalone_host_state = live_state
                self._delegated_ansible_facts_overrides = live_namespace_overrides
        except BaseException:
            self._standalone_delegated_facts = live_delegated
            # Ordinary local writes still survive a failed delegated batch.
            absorb(False, rescue_overrides)
            raise
        live_vars.update(staged_vars)
        live_overrides.update(staged_overrides)
        if live_state is not None:
            live_state.update(staged_state)
        live_namespace_overrides.update(staged_namespace_overrides)
        if rescue_overrides is not None:
            rescue_overrides.extend(staged_rescue)
        for _, result, _, _ in pending_facts:
            result.pop("_ansiroll_vars", None)

    def _resolve_task_loop(self, task, ctx):
        loop = task.get("loop")
        if loop is None:
            return None, None, False
        try:
            return self._resolve_loop(loop, ctx), None, False
        except _CapturedTemplateError as ex:
            result = {"failed": True, "changed": False, "msg": str(ex)}
        except jinja2.UndefinedError as ex:
            # Only undefined loop values are deferred until the task's
            # condition has had a chance to skip it.
            try:
                skipped = not self.when(self._when_of(task), ctx)
            except ConditionalError:
                skipped = False
            if skipped:
                result = self._conditional_skip()
            else:
                message = "Task failed: %s" % ex if _core_at_least(2, 19) else str(ex)
                result = {"failed": True, "changed": False, "msg": message}
        except Exception as ex:
            result = {"failed": True, "changed": False, "msg": str(ex)}
        return None, result, self._ignore_before_validation(task)

    def _resolve_loop(self, loop, ctx):
        items = _mark_unsafe(self._resolve_loop_items(loop, ctx))
        if not isinstance(loop, list) or not _legacy_templating():
            return items
        # Legacy core can template an inline item again when the task reads it.
        # Limit this to output authored entirely as literals in the playbook,
        # so values flowing from vars, lookups or filters stay data.
        for i, source in enumerate(loop):
            if type(source) is not str or type(items[i]) is not _UnsafeText:
                continue
            parsed = self.templater.env.parse(source)
            if all(isinstance(node, jinja2.nodes.Output) and
                   all(isinstance(part, (jinja2.nodes.Const, jinja2.nodes.TemplateData))
                       for part in node.nodes)
                   for node in parsed.body):
                items[i] = str(items[i])
        return items

    def _resolve_loop_items(self, loop, ctx):
        if isinstance(loop, dict) and "__ansiroll_lookup" in loop:
            name = loop["__ansiroll_lookup"]
            if name == "sequence":
                return self._resolve_sequence_loop(loop.get("terms"), ctx)
            # Defer undefined lookup terms to the task condition, before a
            # lookup can turn them into loop items or different errors.
            terms = _fail_on_undef(self.template(loop.get("terms"), ctx))
            if not isinstance(terms, list):
                terms = [terms]
            try:
                return _loop_lookup(name, terms)
            except _UnsupportedLookup:
                vals = self.templater._plugin_lookup(name, terms, {})
                if _is_undef(vals):
                    vals._fail_with_undefined_error()
                return vals
        items = _fail_on_undef(self.template(loop, ctx))
        if not isinstance(items, list):
            if _core_at_least(2, 19):
                message = "The `loop` value must resolve to a 'list', not %r." % _type_name(items)
            else:
                message = "Invalid data passed to 'loop', it requires a list, got this instead: %s" % items
            raise ValueError(message)
        return items

    def _resolve_sequence_loop(self, terms, ctx):
        if terms is None:
            terms = [""]
        elif isinstance(terms, str):
            terms = [terms]
        elif not isinstance(terms, list):
            terms = [terms]

        out = []
        for term in terms:
            rendered = self.template(term, ctx)
            out.extend(_sequence_items(str(rendered)))
        return out

    def _attempt_count(self, task, ctx):
        """Total runs for a task (TaskExecutor._execute's attempt loop)."""
        until = task.get("until")
        raw = task.get("retries")
        retries = None if raw is None else int(self.template(raw, ctx) or 0)
        if _core_at_least(2, 16):
            # 2.16+: `retries` alone retries until the task succeeds; unset
            # retries default to 3 only when `until` is set.
            if retries is not None:
                return 1 + max(0, retries)
            return 4 if until else 1
        # Older cores only retry with `until`; the Task field defaults to 3.
        if not until:
            return 1
        if retries is None:
            return 3
        return 1 if retries <= 0 else retries + 1

    def _exec_notifying_task(self, task, ctx, become, notifications):
        # Like TaskExecutor.post_validate, resolve notify after when and
        # before dispatch, including on unchanged tasks and per loop item.
        no_log, blocked = self._resolve_task_no_log(task, ctx)
        if blocked is not None:
            return {**blocked, "_ansiroll_no_log": no_log}, None, None
        try:
            names = self._notification_names(task, ctx)
        except Exception as ex:
            return {"failed": True, "changed": False,
                    "msg": "Failed to template notify: %s" % ex, "_ansiroll_no_log": no_log}, None, None
        fact_host = None
        fact_host_present = None
        concrete = task if task.get("no_log") in (None, no_log) else dict(task, no_log=no_log)
        if task.get("delegate_to") and task["action"].rsplit(".", 1)[-1] == "set_fact":
            try:
                flag = _fail_on_undef(self.template(task.get("delegate_facts", False), ctx))
                delegate_facts = flag != _OMIT and _boolean(flag, strict=True)
                target = None
                if delegate_facts or not self.delegate_on_target:
                    target = _fail_on_undef(self.template(task["delegate_to"], ctx))
                    if target == _OMIT:
                        target = None
                    elif not isinstance(target, str) or not target:
                        raise ValueError("delegate_to must resolve to a nonempty host name")
                if self.delegate_on_target and delegate_facts and target is not None:
                    raise ValueError("delegate_facts is incompatible with ansiroll_delegate_on_target")
                hostvars = self.vars.get("hostvars")
                first_hosts = None
                if (self._standalone_delegated_facts is not None and not self._standalone_delegated_facts
                        and delegate_facts and target is not None and target != self.host
                        and _looks_templated(hostvars) and not isinstance(hostvars, _NO_TEMPLATE)):
                    # The first write has no replay view yet. Validate the
                    # authored mapping while task errors can still be handled.
                    hosts = self.templater.resolve_variable("hostvars", hostvars, ctx, strict=True)
                    if _is_undef(hosts):
                        hosts._fail_with_undefined_error()
                    first_hosts = hosts if isinstance(hosts, dict) else {}
                fact_host = self._delegated_fact_host(target, hostvars=first_hosts) if delegate_facts else None
                if first_hosts is not None and fact_host not in _LOCALHOST_NAMES:
                    fact_host_present = fact_host in first_hosts
                concrete = dict(concrete, delegate_to=target, delegate_facts=bool(fact_host))
            except Exception as ex:
                return {"failed": True, "changed": False,
                        "msg": "Failed to resolve delegated fact host: %s" % ex, "_ansiroll_no_log": no_log}, None, None
        res = self._exec_with_retries(concrete, ctx, become)
        res["_ansiroll_no_log"] = no_log
        if concrete is not task:
            self._task_provenance[id(task)] = self._task_provenance.pop(id(concrete), {"mode": "native-agent"})
            self._task_diff_modes[id(task)] = self._task_diff_modes.pop(id(concrete), False)
        if notifications is not None and not _result_failed(res):
            notifications.extend(names)
        return res, fact_host, fact_host_present

    def _exec_with_retries(self, task, ctx, become=False):
        until = task.get("until")
        attempts = self._attempt_count(task, ctx)
        if attempts <= 1 and not (until and not _core_at_least(2, 16)):
            result = self._exec_one(task, ctx, become)
            result.pop("_ansiroll_unknown_outcome", None)
            result.pop("_ansiroll_action_skipped", None)
            return result

        delay = float(self.template(task.get("delay"), ctx) or 0)
        if delay < 0:
            delay = 1
        args_cache = {}
        attempt_ctx = dict(ctx)
        retry_diagnostics = {}
        seen_diagnostics = set()
        for attempt in range(1, attempts + 1):
            res = self._exec_one(task, attempt_ctx, become, attempt=attempt, args_cache=args_cache)
            diagnostics = getattr(res, "callback_diagnostics", None) or {}
            for key in ("warnings", "deprecations"):
                for summary in diagnostics.get(key) or ():
                    # Controller summaries have already crossed the JSON wire.
                    entry = key, json.dumps(summary, sort_keys=True)
                    if entry not in seen_diagnostics:
                        seen_diagnostics.add(entry)
                        retry_diagnostics.setdefault(key, []).append(summary)
            if retry_diagnostics:
                if not isinstance(res, _ExecutorResult):
                    res = _ExecutorResult(res)
                res.callback_diagnostics = dict(diagnostics, **retry_diagnostics)
            if (res.pop("_ansiroll_action_skipped", False) or res.pop("_ansiroll_unknown_outcome", False)
                    or res.get("unreachable") or attempts <= 1):
                return res
            if task.get("register"):
                attempt_ctx[task["register"]] = _registered_result(task, res)
            # 2.16+: without `until` the default condition is `not failed`.
            if until:
                try:
                    if _core_at_least(2, 19):
                        with self._strict_vars():
                            done = self.when(until, attempt_ctx, keyword="until")
                    else:
                        done = self.when(until, attempt_ctx, keyword="until")
                except ConditionalError as ex:
                    # Ansible replaces the module result with the error.
                    return {"failed": True, "changed": False, "msg": str(ex)}
            else:
                done = not res.get("failed")
            if done:
                return res
            if attempt < attempts and delay > 0:
                time.sleep(delay)
        # Out of attempts: TaskExecutor reports attempts = retries - 1 and
        # marks the result failed. From 2.21 an evaluated failed_when result
        # still decides `failed` (UnifiedTaskResult.failed).
        if not isinstance(res, _ExecutorResult):
            res = _ExecutorResult(res)
        res.set_executor_field("attempts", attempts - 1)
        fw_result = res.get("failed_when_result")
        modern_result = _core_at_least(2, 21)
        action_failed = res.get("failed")
        if (modern_result and isinstance(fw_result, bool)
                and task.get("failed_when") is not None):
            res["failed"] = fw_result
        else:
            res["failed"] = True
        if _core_at_least(2, 19) and (not modern_result or action_failed):
            # Core projects the captured task error as a traceback string.
            # From 2.21 exhaustion alone no longer creates a captured error.
            config = ctx.get("__ansiroll_controller_config") or {}
            modes = config.get("DISPLAY_TRACEBACK") or ()
            if "always" in modes or ("error" in modes and "never" not in modes):
                if "Traceback (most recent call last)" not in str(res.get("exception") or ""):
                    res["exception"] = "(traceback missing)"
            else:
                res["exception"] = "(traceback unavailable)"
        return res

    def _render_action_args(self, raw_args, ctx, args_cache, *, source_task=None):
        if args_cache is None:
            args_cache = {}
        if "args" not in args_cache:
            argument_layers = (source_task or {}).get("_file_source_argument_layers")
            if argument_layers:
                raw_args = dict(raw_args)
                sources = []
                for layer in argument_layers:
                    source = self.templater.render_string(raw_args.pop(layer), ctx)
                    if not isinstance(source, dict):
                        _fail_on_undef(source)
                        if source == _OMIT or layer == "_variable_params" and _legacy_templating():
                            continue
                        raise ValueError("file source arguments must resolve to a dictionary")
                    sources.append(source)
                inherited = {key: raw_args.pop(key) for key in source_task["_file_source_inherited_args"]}
                expanded = {}
                for source in reversed(sources):
                    expanded.update({key: source[key] for key in source if key not in raw_args and key not in expanded})
                inherited = {key: value for key, value in inherited.items() if key not in expanded}
                args = {**self.template(inherited, ctx), **expanded, **self.template(raw_args, ctx)}
            else:
                args = self.template(raw_args, ctx)
            if source_task and source_task.get("_file_source_defaults"):
                args = {**self._render_file_source_defaults(source_task, ctx, args.keys()), **args}
            args_cache["args"] = args
        return args_cache["args"]

    def _execution_flag(self, task, key, ctx, default):
        authored = task.get(key)
        check_mode = key == "check_mode"
        become = key == "become_override"
        omit_token = ctx.get("omit")
        applied = self._bound_apply_flag(authored, ctx)
        applied_omit = isinstance(applied, _OmittedApplyBecome)
        value = _KEYWORD_OMIT if applied_omit else self._execution_flag_value(applied, ctx, keyword=key)
        legacy_omit = ((check_mode or become or key == "diff") and _legacy_templating()
                       and isinstance(omit_token, str)
                       and omit_token.startswith("__omit_place_holder__") and value == omit_token)
        omitted = isinstance(value, _Omit) or value is _KEYWORD_OMIT or legacy_omit
        if omitted:
            fallback = applied.fallback if applied_omit else self._bound_apply_flag(
                task.get(key + "_on_omit", default), ctx)
            if isinstance(fallback, _OmittedApplyBecome):
                fallback = fallback.fallback
            if become and _legacy_templating() and not applied_omit:
                value = bool(fallback)
            elif become:
                # An ordinary child renders the inherited keyword when its
                # enclosing apply field omitted itself.
                if applied_omit:
                    fallback = self._execution_flag_value(fallback, ctx, keyword=key)
                try:
                    value = fallback is not None and _boolean(fallback, strict=True)
                except TypeError as ex:
                    raise ValueError("invalid inherited become value") from ex
            elif check_mode and fallback == "invocation":
                return self._invocation_check_mode, omitted
            elif (check_mode or key == "diff") and fallback == "invalid":
                raise ValueError("invalid inherited %s value" % key)
            else:
                value = self._execution_flag_value(fallback, ctx, keyword=key, on_omit=True)
        applied_become = isinstance(authored, dict) and authored.get("__ansiroll_apply_flag__") == "become"
        if become and (omitted or applied_become or (value is None and key in task)):
            # Validate the resolved keyword before checking inventory for the
            # execution host. Delegation resolves that host on the controller.
            effective = value is not None and _boolean(value, strict=True)
            if not (self.delegate_fn and task.get("delegate_to")):
                inventory_become = ctx.get("ansible_become")
                if inventory_become is not None:
                    if omitted:
                        inventory_ctx = self._check_mode_template_context(ctx)
                        value = _fail_on_undef(self.template(inventory_become, inventory_ctx))
                    else:
                        value = self._execution_flag_value(inventory_become, ctx, keyword=key)
                    return _boolean(value, strict=True), True
            return effective, True
        if value is None and key == "diff" and authored is not None:
            if _legacy_templating() and _bare_null_variable(authored, ctx):
                config = ctx.get("__ansiroll_controller_config") or {}
                value = config.get("DEFAULT_NULL_REPRESENTATION")
            elif _legacy_non_native(ctx):
                raise TypeError("Invalid boolean value for 'diff'")
            if value is None:
                return False, omitted
        if value is None:
            explicit_check_mode = check_mode and (authored is not None or task.get("check_mode_null"))
            return (False if explicit_check_mode else default), omitted
        return _boolean(value, strict=True), omitted

    def _execution_flag_value(self, value, ctx, *, keyword, on_omit=False):
        value = self._bound_apply_flag(value, ctx)
        if keyword == "check_mode":
            if isinstance(value, dict):
                if value == {"__ansiroll_invocation_check_mode__": True}:
                    return self._invocation_check_mode
                if "__ansiroll_raw_apply_check_mode__" in value:
                    # A child's omit restores and validates the original
                    # inherited keyword without evaluating it again.
                    if on_omit:
                        raise ValueError("invalid inherited check_mode value")
                    value = value["__ansiroll_raw_apply_check_mode__"]
        become = keyword in ("become", "become_override")
        legacy_become = (become and isinstance(value, str) and _legacy_templating()
                         and not isinstance(value, _NO_TEMPLATE + (_LegacyNativeText,)))
        if legacy_become:
            bare = re.match(r"^\{\{\s*(\w+)\s*\}\}$", value)
            if bare is not None:
                raw = dict.get(ctx, bare.group(1), ...)
                if raw is None:
                    return (ctx.get("__ansiroll_controller_config") or {}).get("DEFAULT_NULL_REPRESENTATION")
                if isinstance(raw, Number):
                    return raw
        keyword_template = keyword == "check_mode" or become or (keyword == "diff" and _core_at_least(2, 19))
        if keyword_template and isinstance(value, str):
            ctx = self._check_mode_template_context(ctx, become=become)
        rendered = _fail_on_undef(self.template(value, ctx))
        return "" if legacy_become and rendered is None and _legacy_non_native(ctx) else rendered

    @staticmethod
    def _check_mode_template_context(ctx, *, become=False):
        native_keyword = _core_at_least(2, 19)
        mode = native_keyword
        if become and not native_keyword:
            config = ctx.get("__ansiroll_controller_config") or {}
            if config.get("DEFAULT_JINJA2_NATIVE") is True:
                mode = _LEGACY_NATIVE_KEYWORD
        ctx = {**ctx, _CHECK_MODE_TEMPLATE: mode}
        if native_keyword and ctx.get("omit") is _OMIT:
            ctx["omit"] = _KEYWORD_OMIT
        return ctx

    @staticmethod
    def _bound_apply_flag(value, ctx):
        if isinstance(value, dict) and "__ansiroll_apply_flag__" in value:
            bound = ctx[_INCLUDE_APPLY_FLAGS][value["__ansiroll_apply_flag__"]]
            return Runtime._resolve_omitted_apply_become(value, bound)
        return value

    @staticmethod
    def _resolve_omitted_apply_become(value, bound):
        if not isinstance(bound, _OmittedApplyBecome) or "on_omit" not in value:
            return bound
        fallback = value["on_omit"]
        if isinstance(fallback, dict) and "__ansiroll_apply_flag__" in fallback:
            fallback = Runtime._resolve_omitted_apply_become(fallback, bound.parent)
            if isinstance(fallback, _OmittedApplyBecome):
                fallback = fallback.fallback
        return _OmittedApplyBecome(fallback, bound.parent)

    def _resolve_task_no_log(self, task, ctx):
        try:
            value, _ = self._execution_flag(task, "no_log", ctx, False)
            return value, None
        except Exception as ex:
            # A failed no_log expression must never expose its diagnostics.
            return True, {"failed": True, "changed": False, "msg": str(ex)}

    def _render_file_source_defaults(self, task, ctx, provided):
        keys = set(task["_file_source_default_keys"]) - provided
        if not keys:
            return {}
        selected = {}
        for entry in task["_file_source_defaults"]:
            templated = isinstance(entry, str)
            layer = self.templater.render_string(entry, ctx) if templated else entry
            if not isinstance(layer, dict) or set(layer) == {"__ansiroll_unsafe__"}:
                _fail_on_undef(layer)
                raise ValueError("file source module_defaults must resolve to a dictionary")
            for key in keys & layer.keys():
                selected[key] = layer, templated
        return _strip_omit({key: layer[key] if templated else self.template(layer[key], ctx)
                            for key, (layer, templated) in selected.items()})

    def _exec_one(self, task, ctx, become=False, attempt=None, args_cache=None):
        task_started = time.monotonic()
        inherited_check_mode = self.check_mode
        inherited_transfer_check_mode = self._copy_transfer_check_mode
        inherited_content_diff_mode = self._copy_content_diff_mode
        inherited_diff_mode = self.diff_mode
        inherited_become_user = self.become_user
        provenance = {"mode": "native-agent"}
        refreshed_vars = None
        included_vars = None
        included_vars_reference = None
        try:
            modes = args_cache.get("execution_modes") if args_cache is not None else None
            if modes is None:
                check_mode, check_omitted = self._execution_flag(task, "check_mode", ctx, inherited_check_mode)
                diff_mode, diff_omitted = self._execution_flag(task, "diff", ctx, inherited_diff_mode)
                become, become_omitted = self._execution_flag(task, "become_override", ctx, become)
                # Older copy actions gate transfer on PlayContext.
                keep_transfer_mode = check_omitted or task.get("check_mode_null")
                transfer_mode = (self._invocation_check_mode if keep_transfer_mode and not _core_at_least(2, 17)
                                 else inherited_transfer_check_mode)
                content_diff_mode = inherited_content_diff_mode
                if (task.get("special") in ("copy", "template") and diff_omitted
                        and _core_at_least(2, 14) and not _core_at_least(2, 17)):
                    # These Core releases use PlayContext.diff for copy action
                    # content and the restored task flag for module calls.
                    content_diff_mode = inherited_diff_mode
                modes = check_mode, diff_mode, become, transfer_mode, become_omitted, content_diff_mode
                if args_cache is not None:
                    args_cache["execution_modes"] = modes
        except Exception as ex:
            return {"failed": True, "changed": False,
                    "msg": "ansiroll: task raised %s: %s" % (type(ex).__name__, ex),
                    "_ansiroll_unknown_outcome": True}
        try:
            (self.check_mode, self.diff_mode, become, self._copy_transfer_check_mode,
             become_omitted, self._copy_content_diff_mode) = modes
            callback_diff_mode = self.diff_mode or bool(self._copy_content_diff_mode)
            if task.get("loop") is not None and self._copy_content_diff_mode is not None:
                # Core restores the authored task after each loop item and
                # checks its unrendered diff keyword before sending the callback.
                callback_diff_mode = bool(task.get("diff"))
            self._task_diff_modes[id(task)] = callback_diff_mode
            become_user = task.get("become_user")
            if become and become_omitted and not (self.delegate_fn and task.get("delegate_to")):
                become_user = ctx.get("ansible_become_user", become_user)
            if become_user:
                if isinstance(become_user, str):
                    become_user = self.template(become_user, ctx)
                self.become_user = _as_text(become_user)
            missing_archive = task.get("_missing_literal_unarchive_source")
            delegate_fn = self.unarchive_fallback_fn if missing_archive else self.delegate_fn
            delegated = delegate_fn and (task.get("delegate_to") or task.get("fallback"))
            if delegated and (missing_archive or task["action"].rsplit(".", 1)[-1] == "synchronize"):
                self._module_env = None  # TaskExecutor has the delegated inventory context.
            else:
                self._module_env = self._task_environment(task, ctx)
            special = task.get("special")
            if special and (special in ("debug", "set_fact")
                            or not (self.delegate_fn and task.get("delegate_to"))):
                res = self._run_special(special, task, ctx, become, args_cache)
            elif delegated:
                # Forward the call to the controller or delegated host.
                reason = (
                    "delegate_to %s" % task.get("delegate_to")
                    if task.get("delegate_to")
                    else task.get("fallback_reason") or "controller fallback"
                )
                provenance = {
                    "mode": "controller-fallback",
                    "reason": reason,
                }
                if self.native_only:
                    res = {
                        "failed": True,
                        "changed": False,
                        "msg": (
                            "ansiroll: native-only mode rejected task %r: %s"
                            % (task.get("name") or task.get("action"), reason)
                        ),
                    }
                else:
                    # Native unarchive needs its original arguments so Ansible can
                    # resolve delegated vars and apply defaults before removing omit.
                    args = None
                    if not missing_archive:
                        args = _fail_on_undef(_strip_omit(
                            self._render_action_args(task.get("args") or {}, ctx, args_cache)
                        ))
                        if self._is_builtin_unarchive(task):
                            self._normalize_unarchive_options(args)
                        self._executed_task_args = args
                    delegate_task = dict(task, become_omitted=True) if become_omitted else task
                    res = delegate_fn(delegate_task, args, become, ctx)
                    action = task["action"].rsplit(".", 1)[-1]
                    if action == "group_by":
                        # Preserve trust only for controller inventory metadata.
                        refreshed_vars = res.pop("_ansiroll_vars", None)
                    elif action == "include_vars":
                        payload = res.pop("_ansiroll_included_vars", None)
                        included_vars_reference = res.pop("_ansiroll_included_vars_reference", None)
                        if payload is not None:
                            included_vars = json.loads(payload)
            else:
                provenance = {"mode": "real-ansiballz"}
                args = _fail_on_undef(_strip_omit(
                    self._render_action_args(task.get("args") or {}, ctx, args_cache, source_task=task)))
                self._executed_task_args = args
                res = None
                if task.get("fallback") and task["action"] in ("include_vars", "ansible.builtin.include_vars"):
                    detail = ("Set ansiroll_delegate_on_target to false to enable controller dispatch"
                              if self.delegate_on_target else "Standalone execution does not support this task")
                    res = {"failed": True, "changed": False,
                           "msg": "ansiroll: include_vars requires the Ansiroll strategy controller. " + detail}
                elif self._is_builtin_unarchive(task):
                    if task.get("async_val"):
                        res = self._async_check_mode_error(task.get("async_options"))
                    if res is None:
                        self._normalize_unarchive_options(args)
                        res = self._unarchive_creates_skip(args, become)
                if res is None:
                    self._module_source_bytes = self._baked_module_source(task, args)
                    if task.get("async_val") and int(task.get("poll") or 0) == 0:
                        res = self._run_async_module(
                            task["action"], args, become=become,
                            async_val=int(task.get("async_val") or 0), ctx=ctx,
                            options=task.get("async_options"))
                    elif task.get("action") in ("async_status", "ansible.builtin.async_status",
                                                "ansible.legacy.async_status"):
                        res = self._run_async_status(task["action"], args, become, ctx,
                                                     task.get("async_options"))
                    elif task.get("accelerator") and (
                            self.accelerated_modules
                            or task.get("accelerator") == "required"):
                        res = self._run_accelerated_action(task, args, become)
                        if res is not None:
                            provenance = {
                                "mode": "native-agent",
                                "reason": "accelerated action",
                            }
                    if res is None:
                        res = self.run_module(task["action"], args, become=become)
        except Exception as ex:
            res = {"failed": True, "changed": False,
                   "msg": "ansiroll: task raised %s: %s" % (type(ex).__name__, ex)}
        finally:
            self._task_provenance[id(task)] = provenance
            self._module_source_bytes = None
            self._module_env = None
            self.check_mode = inherited_check_mode
            self._copy_transfer_check_mode = inherited_transfer_check_mode
            self._copy_content_diff_mode = inherited_content_diff_mode
            self.diff_mode = inherited_diff_mode
            self.become_user = inherited_become_user
        # Module output is data, never a template (Ansible marks it unsafe).
        res = _ExecutorResult(_mark_unsafe(res), getattr(res, "executor_fields", ()),
                              callback_diagnostics=getattr(res, "callback_diagnostics", None))
        if res.get("_ansiroll_action_skipped"):
            # Core 2.19+ catches an action skip outside its attempt loop.
            attempt = None
        if isinstance(included_vars, dict):
            # Only the include_vars controller reply carries authored definitions.
            res["ansible_facts"] = _IncludedVars(
                (key, _decode_included_var(value))
                for key, value in included_vars.items()
            )
            res["ansible_facts"].controller_reference = included_vars_reference
        if attempt is not None:
            # Available early so changed_when/failed_when can use it.
            res.set_executor_field("attempts", attempt)
        if "rc" in res:
            res.setdefault("failed", res["rc"] not in (0, "0"))
        ectx = ctx
        if (not (res.get("_ansiroll_action_skipped") or res.get("_ansiroll_unknown_outcome") or res.get("unreachable")) and
                (attempt is not None or task.get("changed_when") is not None or task.get("failed_when") is not None)):
            res.setdefault("failed", False)
            res.setdefault("changed", False)
            try:
                ectx = _override_ctx(task, res, ctx, self.template)
            except jinja2.UndefinedError as ex:
                return {"failed": True, "changed": False, "msg": str(ex)}
            if attempt is not None:
                ctx.update(ectx)
        if not (res.get("skipped") or res.get("unreachable") or res.get("_ansiroll_unknown_outcome")):
            self._apply_overrides(task, res, ectx)
        if refreshed_vars is not None:
            res["_ansiroll_vars"] = refreshed_vars
        if self.profile:
            module_profile = res.get("_ansiroll_profile") or {}
            elapsed = time.monotonic() - task_started
            module_total = float(module_profile.get("worker_total") or 0.0)
            key = (task.get("runtime_id") or task.get("uuid") or "",
                   task.get("name") or "", task.get("action") or "")
            total = self.task_profile_totals.setdefault(key, {
                "name": task.get("name"),
                "action": task.get("action"),
                "count": 0,
                "total": 0.0,
                "module": 0.0,
                "engine": 0.0,
                "max": 0.0,
                "worker_identities": {},
            })
            total["count"] += 1
            total["total"] += elapsed
            total["module"] += module_total
            total["engine"] += max(0.0, elapsed - module_total)
            total["max"] = max(total["max"], elapsed)
            identity = module_profile.get("worker_identity")
            if identity:
                identities = total["worker_identities"]
                identities[identity] = identities.get(identity, 0) + 1
        return res

    @staticmethod
    def _omitted_role_directory(path, linked=False):
        marker = "\0hidden:" + hashlib.sha256(os.fsencode(path)).hexdigest()
        return marker + ":link" if linked else marker

    @staticmethod
    def _baked_role_path(parts, directories, aliases):
        prefix = []
        omitted_depth = None
        for index, part in enumerate(parts[:-1]):
            if part in ("", "."):
                continue
            if part == "..":
                if not prefix:
                    return None
                if prefix[-1] == "..":
                    prefix.append("..")
                    if "/".join(prefix) not in directories:
                        return None
                else:
                    if omitted_depth is not None:
                        marker = Runtime._omitted_role_directory("/".join(prefix))
                        if marker + ":parent" in directories:
                            return Runtime._baked_role_physical_path(
                                parts[index + 1:], aliases.get(marker + ":parent"), directories, aliases)
                    prefix.pop()
                    if omitted_depth is not None and len(prefix) < omitted_depth:
                        omitted_depth = None
            else:
                prefix.append(part)
                directory = "/".join(prefix)
                if directory in aliases:
                    target = aliases[directory]
                    prefix = [] if target == "." else target.split("/")
                elif directory not in directories:
                    if omitted_depth is not None or part.startswith("."):
                        marker = Runtime._omitted_role_directory(directory)
                        if (marker + ":link" in directories
                                or Runtime._omitted_role_directory("", linked=True) in directories):
                            return "\0live"
                        if marker in directories:
                            if omitted_depth is None:
                                omitted_depth = len(prefix)
                            continue
                    return None
        path = "/".join(prefix + [parts[-1]])
        if omitted_depth is not None:
            marker = Runtime._omitted_role_directory(path)
            if marker + ":entry" in directories:
                return "\0live"
            return None
        return path

    @staticmethod
    def _baked_role_physical_path(parts, current, directories, aliases):
        """Walk inspected parent routes without needing their original names."""
        for part in parts[:-1]:
            if current not in directories:
                return "\0live"
            if part in ("", "."):
                continue
            if part == "..":
                current = aliases.get(current + ":parent")
            else:
                entry = Runtime._omitted_role_directory(current + "/" + part)
                if entry not in aliases:
                    return None
                current = aliases[entry]
        if current not in directories:
            return "\0live"
        entry = Runtime._omitted_role_directory(current + "/" + parts[-1])
        return "\0live" if entry + ":entry" in directories else None

    @staticmethod
    def _baked_role_traversal(task, src):
        normalized = os.path.normpath(src)
        parts = src.split("/")
        action = (task.get("action") or "").rsplit(".", 1)[-1]
        for base, directories, aliases, blocked, files, metadata, conditional in task["_baked_tree_traversal"]:
            if conditional and parts[0] == task["_baked_tree"]:
                continue
            directories = set(directories)
            traversed = Runtime._baked_role_path(parts, directories, aliases)
            if traversed == "\0live":
                return traversed, {}
            if traversed not in blocked and traversed not in files:
                continue
            # Copy checks the raw pathname for recursive directory handling.
            if action == "copy" and blocked.get(traversed):
                return None, {}
            selected = Runtime._baked_role_path(normalized.split("/"), directories, aliases)
            if selected in blocked:
                return None, {}
            # The selected root may acquire its normalized file after
            # compilation. Fetch it with the original role search order.
            key = files.get(selected) or "\0live"
            meta = (task.get("_baked_meta") or {}).get(key) or {}
            if action == "template" and key is not None:
                raw_meta = metadata.get(traversed) if traversed != selected else None
                payload_group = meta.get("inode_group")
                if raw_meta is not None and (payload_group is None or raw_meta.get("inode_group") != payload_group):
                    meta = raw_meta
                meta = dict(meta, fullpath=os.path.join(base, src))
            return key, meta
        return src, {}

    @staticmethod
    def _uses_baked_role_traversal(task, src):
        if "_baked_tree_traversal" not in task or not isinstance(src, str) or src.startswith(("/", "~")):
            return False
        parts = src.split("/")
        return ".." in parts and parts[-1] not in ("", ".", "..")

    @staticmethod
    def _baked_source_key(task, src):
        if isinstance(src, str) and os.path.isabs(src):
            # Dynamic absolute sources are baked with repeated separators collapsed.
            if src not in (task.get("_baked") or {}):
                collapsed = re.sub(r"/+", "/", src)
                if collapsed in (task.get("_baked") or {}):
                    return collapsed
            return src
        # Role trees are baked under paths relative to files/ or templates/.
        if not task.get("_baked_tree") or not isinstance(src, str):
            return src
        parts = src.split("/")
        if parts[-1] in ("", ".", ".."):
            return src
        normalized = os.path.normpath(src)
        if ".." in parts:
            if Runtime._uses_baked_role_traversal(task, src):
                return Runtime._baked_role_traversal(task, src)[0]
            # Relative Ansible source paths traverse the controller's actual
            # directories. A missing or unbaked component can't be canceled.
            shadowed = (task.get("_baked_tree_shadowed") or {}).get(normalized)
            roots = task.get("_baked_tree_roots")
            if roots:
                is_copy = (task.get("action") or "").rsplit(".", 1)[-1] == "copy"
                for directories, aliases, blocked, files in roots:
                    path = Runtime._baked_role_path(parts, directories, aliases)
                    if path not in blocked and path not in files:
                        continue
                    # Ansible reads the normalized path within the selected root,
                    # but copy checks the traversed path before choosing whether to recurse.
                    traversed_directory = blocked.get(path, False) if isinstance(blocked, dict) else path in blocked
                    if not shadowed and (path not in blocked or traversed_directory):
                        break
                    if normalized in blocked or (is_copy and traversed_directory):
                        return "\0blocked"
                    return files.get(normalized) or src
            if shadowed:
                return src
            directories = set(task.get("_baked_tree_dirs") or ())
            aliases = task.get("_baked_tree_aliases") or {}
            if Runtime._baked_role_path(parts, directories, aliases) not in (task.get("_baked") or {}):
                return src
            return normalized
        lookup = Runtime._baked_direct_lookup(task["_baked_tree"], src, normalized)
        direct = task.get("_baked_direct_sources") or {}
        direct_key = direct.get(lookup)
        if direct_key is not None:
            return direct_key
        if normalized in (task.get("_baked_tree_shadowed") or {}):
            roots = task.get("_baked_tree_traversal")
            candidates = ((root[3], root[4]) for root in roots) if roots is not None else (
                (root[2], root[3]) for root in task["_baked_tree_roots"])
            for blocked, files in candidates:
                if normalized in blocked:
                    break
                if normalized in files:
                    return direct.get(lookup, files[normalized] or "\0live")
            return "\0blocked"
        return direct.get(lookup, normalized)

    @staticmethod
    def _baked_direct_lookup(subdir, src, normalized):
        first = src.split("/", 1)[0]
        if (first == "." and normalized.startswith("~")
                or first != subdir and normalized.split("/", 1)[0] == subdir):
            return "./" + normalized
        return normalized

    @staticmethod
    def _is_builtin_unarchive(task):
        return task.get("_builtin_unarchive", task.get("action") in ("unarchive", "ansible.builtin.unarchive"))

    @staticmethod
    def _normalize_unarchive_options(args):
        if "copy" in args:
            if "remote_src" in args:
                raise ValueError("parameters are mutually exclusive: ('copy', 'remote_src')")
            args["remote_src"] = not _ansible_boolean(args.pop("copy"))

    def _unarchive_creates_skip(self, args, become):
        creates = args.get("creates")
        if not creates:
            return None
        if args.get("src") is None or args.get("dest") is None:
            return {"failed": True, "changed": False, "msg": "src (or content) and dest are required"}
        creates = self._remote_expand_user(creates, become)
        if self._needs_become(become):
            result = self._run_worker_operation("path_exists", {"path": creates}, become=become, raise_on_error=True)
            exists = result["exists"]
        else:
            exists = os.path.exists(creates)
        if exists:
            result = {"skipped": True, "changed": False, "msg": "skipped, since %s exists" % creates}
            if _core_at_least(2, 19):
                result["_ansiroll_action_skipped"] = True
            return result
        return None

    def _baked_module_source(self, task, args):
        """Return controller-side archive bytes for worker-local memory transport."""
        if not self._is_builtin_unarchive(task):
            return None
        decrypt = args.pop("decrypt", True)
        if _ansible_boolean(args.get("remote_src", False)):
            return None
        src = args.get("src")
        key = self._baked_source_key(task, src)
        marker = (task.get("_baked") or {}).get(key)
        lookup_task_id = task.get("runtime_id") if self.controller_source_fn else None
        live_role_source = lookup_task_id and key == "\0live"
        live_archive_source = (lookup_task_id and task.get("_live_archive_source")
                               and isinstance(src, str) and src and key != "\0blocked")
        if (live_role_source or (marker is None and live_archive_source)) and self.native_only:
            raise RuntimeError("ansiroll: native-only mode rejected live controller archive %r" % src)
        if live_role_source:
            marker = self.controller_source_fn(src, lookup_task_id).get("data")
        if marker is None:
            if live_archive_source:
                return self.controller_source_fn(src, lookup_task_id, archive_decrypt=bool(decrypt))["data"]
            raise RuntimeError("unarchive: src %r was not baked into the compiled file" % src)
        data = self._asset_bytes(marker)
        if not task.get("_vault_plaintext") and decrypt and data.startswith(b"$ANSIBLE_VAULT;"):
            raise RuntimeError("Vault archive requires controller decryption. " + _vault_source_recompile_note(task))
        return data

    def _task_environment(self, task, ctx):
        """Resolve the `environment:` keyword to a flat {name: value} dict."""
        entries = task.get("environment")
        if not entries:
            return None
        env = {}
        for entry in entries:
            if isinstance(entry, str):
                entry = self.template(entry, ctx)
            if _is_undef(entry) or entry is None or entry == _OMIT:
                continue
            if not isinstance(entry, dict):
                raise RuntimeError(
                    "environment entries must resolve to dictionaries, got %r" % (entry,))
            for k, v in entry.items():
                try:
                    v = self.template(v, ctx)
                except Exception:
                    # e.g. a play env referencing ansible_env during fact
                    # gathering: Ansible skips that entry.
                    continue
                # Test Undefined first: comparing it to the omit sentinel can raise.
                if _is_undef(v) or v == _OMIT:
                    continue
                env[str(k)] = _as_text(v)
        return env or None

    def _apply_overrides(self, task, res, ctx):
        cw = task.get("changed_when")
        fw = task.get("failed_when")
        module_failed = res.get("failed", False)
        action_exception = res.get("exception")
        module_exception = action_exception or res.get("msg")
        changed_when_failed = False
        rejected_condition = False
        failed_when_diagnostic = None
        try:
            if cw is not None:
                try:
                    res["changed"] = self.when(cw if isinstance(cw, list) else [cw], ctx, strict=True)
                except UntrustedConditional:
                    raise
                except Exception as ex:
                    changed_when_failed = True
                    original_changed = bool(res.get("changed"))
                    res["failed"] = True
                    res.set_executor_field("changed_when_result", str(ex))
                    # Current 2.20+, linear retains a successful module's changed
                    # tally when changed_when itself errors, while displaying
                    # the final failed result as changed=false.
                    if _core_at_least(2, 20):
                        res["changed"] = False
                        if original_changed:
                            res["_ansiroll_tally_changed"] = True
                    if module_failed:
                        res.set_executor_field(
                            "changed_when_suppressed_exception", module_exception or "module failed before changed_when",
                        )
                        res["msg"] = (
                            "Task failed. Module failed. A 'changed_when' expression "
                            "failed. Error rendering expression. %s" % ex
                        )
                    res["exception"] = str(ex)
            # TaskExecutor evaluates failed_when only when changed_when
            # succeeded.
            if fw is not None and not changed_when_failed:
                if cw is not None and task.get("register"):
                    ctx[task["register"]]["changed"] = res["changed"]
                try:
                    fw_result = self.when(fw if isinstance(fw, list) else [fw], ctx, strict=True)
                except UntrustedConditional:
                    raise
                except Exception as ex:
                    # An error while evaluating failed_when fails the task and
                    # is reported through failed_when_result (like Ansible).
                    res["failed"] = True
                    res.set_executor_field("failed_when_result", str(ex))
                    if module_failed:
                        res.set_executor_field(
                            "failed_when_suppressed_exception", module_exception or "module failed before failed_when",
                        )
                    res["exception"] = str(ex)
                    failed_when_diagnostic = "A 'failed_when' expression failed: %s" % ex
                else:
                    res["failed"] = fw_result
                    if fw_result:
                        failed_when_diagnostic = "A 'failed_when' expression evaluated to 'True'."
                    res.set_executor_field("failed_when_result", fw_result)
                    if module_failed and (not fw_result or _core_at_least(2, 21)):
                        res.set_executor_field(
                            "failed_when_suppressed_exception", module_exception or "suppressed by failed_when",
                        )
                        if not fw_result:
                            res.pop("exception", None)
        except UntrustedConditional as ex:
            rejected_condition = True
            res["failed"] = True
            res["msg"] = str(ex)
        if failed_when_diagnostic is not None and _core_at_least(2, 21):
            res.callback_diagnostics = dict(res.callback_diagnostics or {}, exception=failed_when_diagnostic)
        elif res.callback_diagnostics and (
                rejected_condition or not res.get("failed") or res.get("exception") is not action_exception):
            res.callback_diagnostics = {
                name: value for name, value in res.callback_diagnostics.items() if name != "exception"
            }
        if res.get("failed") and "exception" not in res:
            res["exception"] = str(res.get("msg") or "Task failed")

    def _run_special(self, special, task, ctx, become=False, args_cache=None):
        name = special.split(".")[-1]
        if name == "set_fact":
            return self._run_set_fact(task, ctx, args_cache)
        raw_args = task.get("args") or {}
        if name == "assert":
            # Its condition expressions are interpreted only by when().
            raw_args = {k: v for k, v in raw_args.items() if k != "that"}
        args = self._render_action_args(raw_args, ctx, args_cache, source_task=task)
        # Ansible accepts the complete module argument dictionary through a
        # single template, representing it internally as `_raw_params`.
        if (
                isinstance(args, dict)
                and set(args) == {"_raw_params"}
                and isinstance(args["_raw_params"], dict)):
            args = dict(args["_raw_params"])
        if name == "assert" and "_variable_params" in args:
            # Legacy Core parses a templated argument mapping into this field.
            params = args["_variable_params"]
            if params == _OMIT or params == ctx.get("omit", _OMIT):
                params = {}
            if not isinstance(params, dict):
                _fail_on_undef(params)
                raise ValueError("assert args must resolve to a dictionary")
            args = {**params, **{key: value for key, value in args.items() if key != "_variable_params"}}
        authored = task.get("args") or {}
        self._executed_task_args = {**args, "that": authored["that"]} if name == "assert" and "that" in authored else args
        if name == "debug":
            for key, value in args.items():
                try:
                    _fail_on_undef(value)
                except jinja2.UndefinedError as ex:
                    if _core_at_least(2, 19):
                        return {
                            "changed": False, "failed": True,
                            "msg": ("Task failed: Finalization of task args for "
                                    "'ansible.builtin.debug' failed: Error while "
                                    "resolving value for %r: %s" % (key, ex)),
                        }
                    raise
            if "var" in args:
                key = args["var"]
                # `var:` takes an expression (often dotted), evaluated against vars.
                try:
                    val = self.templater.evaluate(key, ctx)
                except VarsFilesError:
                    raise
                except jinja2.UndefinedError as ex:
                    val = _captured(str(ex))
                except Exception:
                    val = ctx.get(key, self.vars.get(key))
                return {"changed": False, key: _debug_var_value(val),
                        "_ansible_verbose_always": True}
            return {
                "changed": False,
                "msg": args.get("msg", "Hello world!"),
                "_ansible_verbose_always": True,
            }
        args = _fail_on_undef(args)
        if name == "fail":
            return {"failed": True, "changed": False, "msg": args.get("msg", "Failed as requested from task")}
        if name in ("template", "copy"):
            return self._run_file_action(name, task, args, ctx, become)
        if name == "assert":
            # `that` entries are expressions, never pre-templated (a templated
            # string would be untrusted input to the evaluator).
            tests = (task.get("args") or {}).get("that", args.get("that", []))
            if isinstance(tests, str):
                tests = [tests]
            try:
                ok = self.when(tests, ctx, keyword=None)
            except ConditionalError as ex:
                return {"failed": True, "changed": False, "msg": str(ex)}
            if ok:
                return {"changed": False, "msg": args.get("success_msg", "All assertions passed")}
            return {"failed": True, "changed": False,
                    "msg": args.get("fail_msg", args.get("msg", "Assertion failed"))}
        return {"failed": True, "changed": False, "msg": "Unsupported special action: %s" % name}

    def _run_set_fact(self, task, ctx, args_cache):
        import keyword

        if args_cache is None:
            args_cache = {}
        if "args" not in args_cache:
            args_cache["args"] = self._set_fact_args(task, ctx)
        args = args_cache["args"]
        self._executed_task_args = args
        cacheable = _boolean(args.get("cacheable", False), strict=True)
        modern = _core_at_least(2, 19)
        reserved = {"true", "false", "none", "True", "False", "None", "not"}
        facts = {}
        keys = sorted(args) if modern and all(isinstance(key, str) for key in args) else args
        for key in keys:
            if key == "cacheable":
                continue
            value = args[key]
            if isinstance(key, _FactKeyTemplate):
                key = _fail_on_undef(self.template(str(key), ctx))
                if modern and isinstance(key, _Omit):
                    return {"failed": True, "changed": False,
                            "msg": "Invalid variable name: fact key resolved to omit"}
            if not isinstance(key, str):
                return {"failed": True, "changed": False,
                        "msg": "Invalid variable name '%s' of type '%s'" % (key, type(key).__name__)}
            is_reserved = key in reserved if modern else keyword.iskeyword(key)
            if is_reserved or not re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]*", key):
                return {"failed": True, "changed": False, "msg": "Invalid variable name '%s'" % key}
            facts[_trust_set_fact_value(key)] = _trust_set_fact_value(value)
        if not facts and _core_at_least(2, 11):
            return {"failed": True, "changed": False,
                    "msg": "No key/value pairs provided, at least one is required for this action to succeed"}
        if task.get("register") and not _core_at_least(2, 12) and _contains_wire_types(facts, _LegacyNativeText):
            # Core 2.10 and 2.11 wrap a registered set_fact result before
            # publishing both the register and the fact values.
            facts = _mark_unsafe(facts, condition_text=True)
        return {"changed": False, "ansible_facts": facts, "_ansible_facts_cacheable": cacheable}

    def _set_fact_args(self, task, ctx):
        raw = dict(task.get("args") or {})
        modern = _core_at_least(2, 19)
        legacy_omit = self._legacy_omit_token if not modern else None

        def omitted(value):
            return isinstance(value, _Omit) or (
                legacy_omit is not None and isinstance(value, str) and value == legacy_omit)

        def finalize(value):
            if omitted(value):
                return _OMIT
            if isinstance(value, dict):
                fields = ((key, finalize(member)) for key, member in value.items())
                return {_mark_unsafe_key(key): member for key, member in fields if member is not _OMIT}
            if isinstance(value, (list, tuple)):
                if modern:
                    members = [member for member in map(finalize, value) if member is not _OMIT]
                else:
                    # Legacy remove_omit visits mappings directly in lists.
                    members = [finalize(member) if isinstance(member, dict) else _fail_on_undef(member)
                               for member in value]
                return tuple(members) if isinstance(value, tuple) else members
            return _fail_on_undef(value)

        source = raw.pop("_variable_params", None)
        free_form = (source is None and set(raw) == {"_raw_params"}
                     and not task.get("set_fact_raw_params_is_fact") and isinstance(raw["_raw_params"], str))
        if free_form:
            source = raw["_raw_params"]
        params = {}
        if source is not None:
            params = self.templater.render_string(source, ctx)
            if _is_undef(params):
                _fail_on_undef(params)
            if not isinstance(params, dict) or set(params) == {"__ansiroll_unsafe__"}:
                if free_form:
                    raw["_raw_params"] = params
                elif modern:
                    if not omitted(params):
                        raise ValueError("set_fact args must resolve to a dictionary")
                elif _core_at_least(2, 14, 3) or (_core_at_least(2, 13, 8) and not _core_at_least(2, 14)):
                    raise ValueError("invalid or malformed argument: '%s'" % _as_text(params))
                params = {}
            elif free_form:
                raw.pop("_raw_params")
        explicit_templates = set(task.get("set_fact_key_templates", ()))
        if modern:
            # Core sorts the combined keys before evaluating any values, including omit.
            sorted(set(params) | raw.keys())
        # Modern Core checks only the surviving value for a key. Keeping a
        # lazy mapping here avoids evaluating shadowed aliases and lookups.
        args = {}
        for key in params:
            if key not in raw or not modern:
                value = finalize(params[key])
                if value is not _OMIT:
                    args[key] = value
        for key, value in raw.items():
            normalized = finalize(value if free_form else self.template(value, ctx))
            args.pop(key, None)
            if normalized is not _OMIT:
                if (type(value) is str
                        and _legacy_templating()
                        and (ctx.get("__ansiroll_controller_config") or {}).get("DEFAULT_JINJA2_NATIVE") is True
                        and ((type(normalized) is _LegacyNativeText and _looks_templated(normalized))
                             or (isinstance(normalized, (dict, list, tuple))
                                 and _contains_wire_types(normalized, _UnsafeText)))):
                    normalized = self._preserve_authored_native_fact(value, normalized)
                args[_FactKeyTemplate(key) if key in explicit_templates else key] = normalized
        return _mark_unsafe(args)

    def _preserve_authored_native_fact(self, source, value):
        # Only the text in an authored Jinja literal can be restored as
        # template source. Never infer trust from the rendered value alone.
        try:
            parsed = self.templater.env.parse(source)
        except jinja2.TemplateSyntaxError:
            return value
        nodes = jinja2.nodes
        if len(parsed.body) != 1 or not isinstance(parsed.body[0], nodes.Output):
            return value
        output = parsed.body[0].nodes
        if len(output) != 1:
            return value
        expression = output[0]
        if type(value) is _LegacyNativeText:
            if (isinstance(expression, nodes.Filter) and expression.name == "string"
                    and not expression.args and not expression.kwargs
                    and expression.dyn_args is None and expression.dyn_kwargs is None
                    and isinstance(expression.node, nodes.Const) and expression.node.value == value):
                return _AuthoredNativeFactText(value)
            return value
        if not isinstance(expression, nodes.Const) or not isinstance(expression.value, str):
            return value

        def restore(member):
            if isinstance(member, dict):
                return {key: restore(item) for key, item in member.items()}
            if isinstance(member, list):
                return [restore(item) for item in member]
            if isinstance(member, tuple):
                return tuple(map(restore, member))
            if type(member) is _UnsafeText:
                return _AuthoredNativeFactText(member)
            return member

        return restore(value)

    def _run_accelerated_action(self, task, args, become=False):
        name = str(task.get("action") or "").split(".")[-1]
        classification = task.get("accelerator")
        required = classification == "required"
        if not required and name not in self.accelerated_modules:
            return None
        if classification not in ("always", "dynamic", "required"):
            return None
        from ansiroll.accelerated_modules import can_accelerate, run
        checked_started = time.monotonic()
        if classification == "dynamic" and not can_accelerate(
                name, args, check_mode=self.check_mode):
            return None
        checked_time = time.monotonic() - checked_started
        started = time.monotonic()
        worker_identity = None
        options = dict(task.get("accelerator_options") or {})
        options["diff_mode"] = bool(self.diff_mode)
        if self._needs_become(become):
            result = self._run_worker_accelerated(
                name, args, become=True,
                options=options,
            )
            worker = self._workers.get((True, self.become_user))
            if worker:
                worker_identity = worker.get("identity")
        else:
            result = run(name, args, check_mode=self.check_mode,
                         environment=self._module_env,
                         options=options)
        if result is None:
            if required:
                return {
                    "failed": True,
                    "changed": False,
                    "msg": (
                        "ansiroll: replacement-safe accelerator %s "
                        "could not start its execution worker" % name
                    ),
                }
            return None
        if isinstance(result, dict) and result.get("_ansiroll_fallback"):
            if required:
                return {
                    "failed": True,
                    "changed": False,
                    "msg": (
                        "ansiroll: replacement-safe accelerator %s "
                        "violated its no-fallback contract" % name
                    ),
                }
            return None
        if self.profile and isinstance(result, dict):
            profile = {
                "action": task.get("action"),
                "module": "accelerated.%s" % name,
                "worker_load": checked_time,
                "worker_cached": True,
                "worker_run": time.monotonic() - started,
                "worker_total": time.monotonic() - checked_started,
                "worker_identity": worker_identity,
            }
            self._record_profile(profile)
            result["_ansiroll_profile"] = profile
        return result

    def _record_profile(self, profile):
        name = str(profile.get("module") or profile.get("action") or "unknown")
        total = self.profile_totals.setdefault(name, {
            "count": 0, "worker_load": 0.0, "worker_run": 0.0,
            "worker_total": 0.0, "worker_identities": {},
        })
        total["count"] += 1
        for key in ("worker_load", "worker_run", "worker_total"):
            total[key] += float(profile.get(key) or 0.0)
        identity = profile.get("worker_identity")
        if identity:
            identities = total["worker_identities"]
            identities[identity] = identities.get(identity, 0) + 1

    def _run_worker_accelerated(self, name, args, become=False, options=None):
        try:
            w = self._get_worker(bool(become))
            req = {"op": "accelerated", "name": name, "args": args,
                   "check_mode": self.check_mode, "env": self._module_env,
                   "options": options or {}}
            self._frame_send(w["proc"], req)
            resp = self._frame_recv(w["proc"])
            if resp is None:
                raise RuntimeError("worker closed unexpectedly")
            if isinstance(resp, dict) and resp.get("_ansiroll_fallback"):
                return None
            return resp
        except Exception:
            self._close_workers()
            return None

    def _run_worker_operation(self, op, args, become=False, *, raise_on_error=False):
        """Run an internal worker operation on the target filesystem."""
        try:
            w = self._get_worker(bool(become))
            self._frame_send(w["proc"], {
                "op": op, "args": args, "check_mode": self.check_mode,
                "env": self._module_env,
            })
            response = self._frame_recv(w["proc"])
            if response is None:
                raise RuntimeError("worker closed unexpectedly")
            return response
        except Exception as ex:
            detail = self._worker_stderr(bool(become)) if raise_on_error else ""
            self._close_workers()
            if raise_on_error:
                if detail:
                    raise RuntimeError("%s: %s" % (ex, detail)) from ex
                raise
            return None

    def _async_dir_option(self, ctx, options, version):
        """Resolve the configured shell option and its task overrides."""
        env = self._module_env or {}
        if version < (2, 12) and "ANSIBLE_ASYNC_DIR" in env:
            return env["ANSIBLE_ASYNC_DIR"]
        value = (ctx or {}).get("ansible_async_dir")
        if value is None or _is_undef(value):
            value = options.get("dir", "~/.ansible_async")
        return _as_text(self.template(value, ctx))

    def _remote_expand_user(self, path, become):
        """ActionBase._remote_expand_user: a bare ~ means the become user's home."""
        if not path.startswith("~"):
            return path
        head, sep, rest = path.partition(os.path.sep)
        if head == "~" and become and self.become_user:
            head = "~%s" % self.become_user
        return os.path.expanduser(head) + sep + rest

    def _run_async_status(self, action, args, become, ctx, options=None):
        """ansible.builtin.async_status action plugin around its module."""
        options = options or {}
        version = tuple(options.get("version", (2, 21)))
        unsupported = sorted(set(args) - {"jid", "mode"})
        if unsupported:
            if version >= (2, 13):
                msg = ("Unsupported parameters for (%s) module: %s. "
                       "Supported parameters include: jid, mode." %
                       (action, ", ".join(unsupported)))
            else:
                msg = "Invalid options for %s: %s" % (action, ",".join(unsupported))
            return {"failed": True, "changed": False, "msg": msg}
        async_dir = self._async_dir_option(ctx, options, version)
        module_args = dict(args, _async_dir=async_dir)
        if version < (2, 12):
            if "jid" not in args:
                return {"failed": True, "msg": "jid is required"}
            return self.run_module(action, module_args, become=become)

        module_args["_async_dir"] = self._remote_expand_user(async_dir, become)
        modern_flags = version >= (2, 19)
        stopped = False if modern_flags else 0
        results = {
            "started": stopped, "finished": stopped, "stdout": "", "stderr": "",
            "stdout_lines": [], "stderr_lines": [],
        }
        if "jid" not in args:
            if version[:2] == (2, 12):
                results.update(failed=True, msg="jid is required")
                return results
            return {"failed": True, "changed": False, "msg": "missing required arguments: jid"}
        mode = args.get("mode", "status")
        if version >= (2, 13) and mode not in ("status", "cleanup"):
            message = "value of mode must be one of: status, cleanup, got: %s" % _as_text(mode)
            return {"failed": True, "changed": False, "msg": message.rstrip()}

        jid = _as_text(args["jid"])
        results["ansible_job_id"] = jid
        log_path = os.path.join(module_args["_async_dir"], jid)
        if mode == "cleanup":
            results["erased"] = log_path
        else:
            results["results_file"] = log_path
            results["started"] = True if modern_flags else 1
        results = _f_combine(results, self.run_module(action, module_args, become=become),
                             recursive=True)
        if modern_flags:
            for convert in ("started", "finished"):
                results[convert] = bool(results[convert])
        return results

    def _async_check_mode_error(self, options):
        if self.check_mode and tuple((options or {}).get("version", (2, 21))) < (2, 17):
            return {"failed": True, "changed": False,
                    "msg": "check mode and async cannot be used on same task."}
        return None

    def _run_async_module(self, action, args, become=False, async_val=0, ctx=None,
                          options=None):
        meta = self.modules.get(action)
        if meta is None:
            return None
        options = options or {}
        version = tuple(options.get("version", (2, 21)))
        error = self._async_check_mode_error(options)
        if error is not None:
            return error
        params = self._module_params(args)
        # The wrapper and its module receive the same task environment.
        env = dict(self._module_env or {})
        env["ANSIBLE_ASYNC_DIR"] = self._async_dir_option(ctx, options, version)
        try:
            ack = self._run_async_via_worker(
                meta, params, become, env=env,
                time_limit=async_val, version=version,
                poll_before_timeout=options.get("poll_before_timeout", False))
        except Exception as ex:
            detail = self._worker_stderr(bool(become))
            self._close_workers()
            return _ExecutorResult({
                "failed": True,
                "changed": False,
                "msg": "ansiroll: async worker failed for %s (%s); launch outcome is unknown%s"
                       % (meta["module_fqn"], ex, (": " + detail) if detail else ""),
                "module_stderr": detail,
                "_ansiroll_unknown_outcome": True,
            }, ("module_stderr",))
        if not ack.get("failed"):
            ack["changed"] = True
        return ack

    def _run_file_action(self, name, task, args, ctx, become=False, *, template_vars=None):
        """Run template/copy like their action plugins, with src baked at
        compile time.

        Mirrors ansible's plugins/action/template.py and copy.py: render the
        source, compare its sha1 with a stat of dest, then let the official
        ``copy`` module (content differs) or ``file`` module (attributes only)
        apply it, so validate/backup/force/mode/owner/symlink handling and
        the result keys are the official ones."""
        args = _strip_omit(args)
        if not isinstance(args, dict):
            return {"failed": True, "changed": False,
                    "msg": "%s: arguments must be a dictionary" % name}
        args = dict(args)
        for internal in ("_original_basename", "_diff_peek"):
            if args.get(internal) is not None:
                return {"failed": True, "changed": False,
                        "msg": 'Invalid parameter specified: "%s"' % internal}
        baked = task.get("_baked") or {}
        src = args.get("src")
        meta = {}
        lmode = None
        if name == "template":
            for key in ("src", "dest", "state", "newline_sequence"):
                value = args.get(key)
                if value is not None and not isinstance(value, str):
                    return {"failed": True, "changed": False,
                            "msg": "%s is expected to be a string, but got %s instead"
                                   % (key, type(value))}
            newline_sequence = args.get("newline_sequence", "\n")
            wrong = ["\\n", "\\r", "\\r\\n"]
            if newline_sequence in wrong:
                newline_sequence = ["\n", "\r", "\r\n"][wrong.index(newline_sequence)]
            if args.get("state") is not None:
                return {"failed": True, "changed": False,
                        "msg": "'state' cannot be specified on a template"}
            if src is None or args.get("dest") is None:
                return {"failed": True, "changed": False,
                        "msg": "src and dest are required"}
            if newline_sequence not in ("\n", "\r", "\r\n"):
                return {"failed": True, "changed": False,
                        "msg": "newline_sequence needs to be one of: \n, \r or \r\n"}
        dest = args.get("dest")
        if name == "copy":
            content = args.get("content")
            failure = None
            if not src and content is None:
                failure = "src (or content) is required"
            elif not dest:
                failure = "dest is required"
            elif src and content is not None:
                failure = "src and content are mutually exclusive"
            elif content is not None and str(dest).endswith("/"):
                failure = "can not use content with a dir as dest"
            if failure:
                return {"failed": True, "changed": False, "msg": failure}
            if content is None and _ansible_boolean(args.get("remote_src", False)):
                action = task.get("action")
                if action not in self.modules:
                    action = _COPY_MODULE
                builtin = self.modules.get(_COPY_MODULE, {}).get("module_fqn")
                if action == _COPY_MODULE or (builtin and self.modules[action].get("module_fqn") == builtin):
                    args.pop("decrypt", None)
                return self.run_module(action, _fail_on_undef(args), become=become)
        else:
            content = None

        if content is not None:
            if isinstance(content, (dict, list)):
                content = json.dumps(content)
            data = _as_text(content).encode("utf-8", "surrogateescape")
            prefix = "tmp" if task.get("_copy_legacy_stage") else "."
            source_rel = prefix + _random_suffix()
            source_display = os.path.join(_tempfile_dir(), source_rel)
            if args.get("mode") == "preserve":
                # The copy action preserves the mode of its mkstemp source.
                import stat
                import tempfile

                with tempfile.TemporaryFile() as source:
                    lmode = "0%03o" % stat.S_IMODE(os.fstat(source.fileno()).st_mode)
        else:
            if src is None:
                return {"failed": True, "changed": False, "msg": "%s: src is required" % name}
            if self._uses_baked_role_traversal(task, src):
                key, meta = self._baked_role_traversal(task, src)
            else:
                key = self._baked_source_key(task, src)
                meta = (task.get("_baked_meta") or {}).get(key) or {}
            raw = baked.get(key)
            relative_role_src = task.get("_baked_tree") and isinstance(src, str) and not os.path.isabs(src)
            direct_role_src = relative_role_src and ".." not in src.split("/")
            lookup_task_id = task.get("runtime_id") if relative_role_src else None
            if raw is None and key is not None and self.controller_source_fn and (not relative_role_src or lookup_task_id):
                try:
                    fetched = (self.controller_source_fn(src, lookup_task_id) if lookup_task_id
                               else self.controller_source_fn(src))
                    raw = fetched.get("data")
                    meta = fetched.get("meta") or {}
                    if isinstance(raw, bytes):
                        raw = raw.decode("utf-8", "surrogateescape")
                except Exception as ex:
                    return {"failed": True, "changed": False,
                            "msg": "%s: cannot fetch controller src %r: %s"
                                   % (name, src, ex)}
            if raw is None:
                return {"failed": True, "changed": False,
                        "msg": "%s: src %r was not baked into the compiled file" % (name, src)}
            try:
                raw = self._asset_text(raw)
                if (name == "copy" and not task.get("_vault_plaintext") and _ansible_boolean(args.get("decrypt", True))
                        and raw.startswith("$ANSIBLE_VAULT;")):
                    raise RuntimeError("Vault source requires controller decryption. " + _vault_source_recompile_note(task))
            except Exception as ex:
                return {"failed": True, "changed": False,
                        "msg": "%s: cannot load embedded src %r: %s" % (name, src, ex)}
            fullpath = meta.get("fullpath", src)
            if name == "template" and direct_role_src and meta.get("lookup_roots"):
                lookup = self._baked_direct_lookup(task["_baked_tree"], src, os.path.normpath(src))
                if lookup in meta["lookup_roots"]:
                    fullpath = meta["lookup_roots"][lookup] + src
            source_display = fullpath
            source_rel = os.path.basename(str(fullpath))
            if args.get("mode") == "preserve":
                if meta.get("mode") is None:
                    return {"failed": True, "changed": False,
                            "msg": "%s: mode=preserve needs the source file mode, "
                                   "which was not baked for %r" % (name, src)}
                lmode = "0%03o" % meta["mode"]
            if name == "template":
                tctx = dict(ctx)
                tctx[_TEMPLATE_FILE_TEXT] = True
                if isinstance(tctx.get("omit"), str) and tctx["omit"] == _OMIT:
                    tctx["omit"] = _OMIT
                try:
                    import platform
                    import pwd
                    uid = meta.get("uid")
                    try:
                        uid = pwd.getpwuid(uid).pw_name if uid is not None else uid
                    except Exception:
                        pass
                    action_vars = {
                        "template_host": platform.node(),
                        "template_path": src,
                        "template_fullpath": fullpath,
                        "template_destpath": dest,
                        "template_mtime": (_dt.datetime.fromtimestamp(meta["mtime"])
                                           if meta.get("mtime") is not None else None),
                        "template_uid": uid,
                        "template_run_date": _dt.datetime.now(),
                        "ansible_managed": "Ansible managed",
                    }
                    action_vars = {key: value for key, value in action_vars.items() if key not in tctx}
                    tctx.update(action_vars)
                    if template_vars is not None:
                        template_vars.update(action_vars)
                except Exception:
                    pass
                try:
                    raw, options, header = _template_file_options(raw, args, self.on_warning)
                    rendered = self.templater.render_string(
                        raw, tctx, file_newline=newline_sequence, file_options=options, file_header=header)
                    if _core_at_least(2, 19) and isinstance(rendered, _Omit):
                        return {"failed": True, "changed": False,
                                "msg": "Task failed: A template was resolved to an Omit scalar."}
                    rendered = _native_file_text(rendered) if _core_at_least(2, 19) else _as_text(rendered)
                except Exception as ex:
                    return {"failed": True, "changed": False,
                            "msg": "template: failed to render %s: %s" % (src, ex)}
                encoding = args.get("output_encoding") or "utf-8"
                try:
                    data = rendered.encode(encoding, "surrogateescape")
                except (LookupError, UnicodeError) as ex:
                    return {"failed": True, "changed": False,
                            "msg": "template: %s" % ex}
                # The template action passes mode (resolved for 'preserve'),
                # follow and dest on to copy and drops template-only options.
                args["mode"] = lmode if lmode is not None else args.get("mode")
                args["follow"] = _ansible_bool(args.get("follow", False))
                for key in _template_task_only_args():
                    args.pop(key, None)
            else:
                data = raw.encode("utf-8", "surrogateescape")
        try:
            return self._copy_single_file(
                task, args, data, source_rel, source_display,
                content is not None, lmode, become)
        except _CopyActionError as ex:
            return {"failed": True, "changed": False, "msg": str(ex)}

    def _copy_op(self, op, args, become):
        res = self._run_worker_operation(op, args, become=become)
        if res is None:
            raise _CopyActionError(
                "ansiroll: worker unavailable for %s"
                % ("privileged file transfer" if self._needs_become(become)
                   else "file transfer"))
        return res

    def _copy_remote_stat(self, path, follow, checksum, become):
        """ActionBase._execute_remote_stat on the copy destination."""
        res = self._copy_op("copy_stat", {
            "path": path, "follow": bool(follow), "checksum": bool(checksum),
        }, become)
        if res.get("failed"):
            raise _CopyActionError(
                "Failed to get information on remote file (%s): %s"
                % (path, res.get("msg")))
        return res

    def _copy_expand_user(self, path, become):
        """ActionBase._remote_expand_user: ~ and ~user, as the become user
        when sudo changes identity."""
        if not path.startswith("~"):
            return path
        head, sep, rest = path.partition(os.path.sep)
        if head == "~" and self._needs_become(become) and self.become_user:
            head = "~%s" % self.become_user
        expanded = os.path.expanduser(head)
        if expanded == head:
            return path
        return expanded + sep + rest if sep else expanded

    def _copy_single_file(self, task, args, data, source_rel, source_display,
                          from_content, lmode, become):
        """ansible plugins/action/copy.py ActionModule._copy_file + the
        single-file result handling of ActionModule._run."""
        force = _ansible_bool(args.get("force", "yes"))
        raw = _ansible_bool(args.get("raw", "no"))
        follow = _ansible_bool(args.get("follow", False))
        dest = self._copy_expand_user(str(args.get("dest")), become)
        if dest.endswith("/"):
            dest_file = os.path.join(dest, source_rel)
        else:
            dest_file = dest
        dest_status = self._copy_remote_stat(dest_file, follow, force, become)
        if dest_status.get("exists") and dest_status.get("isdir"):
            if from_content:
                return {"failed": True, "changed": False, "diff": [],
                        "msg": "can not use content with a dir as dest"}
            dest_file = os.path.join(dest, source_rel)
            dest_status = self._copy_remote_stat(dest_file, follow, force, become)
        if dest_status.get("exists") and not force:
            return {"changed": False, "dest": dest, "src": source_display}

        local_checksum = hashlib.sha1(data).hexdigest()
        result = {"diff": []}
        if local_checksum != dest_status.get("checksum"):
            content_diff_mode = self._copy_content_diff_mode
            if content_diff_mode is None:
                content_diff_mode = self.diff_mode
            if content_diff_mode and not raw:
                result["diff"].append(self._copy_diff(
                    task, dest_file, data, source_display, from_content, become))
            transfer_check_mode = self._copy_transfer_check_mode
            if transfer_check_mode is None:
                transfer_check_mode = self.check_mode
            if transfer_check_mode:
                result["changed"] = True
                return result
            if raw:
                # raw=yes transfers the data straight to dest; no module runs.
                put = self._copy_op("copy_stage", {
                    "data": base64.b64encode(data).decode("ascii"),
                    "path": dest_file,
                }, become)
                if put.get("failed"):
                    raise _CopyActionError(
                        "failed to transfer file to %s: %s" % (dest_file, put.get("msg")))
                return {"changed": False, "dest": dest, "src": source_display}
            tmp_src = "source"
            if not task.get("_copy_legacy_stage"):
                tmp_src = ".source" + os.path.splitext(dest_file)[1]
            staged = self._copy_op("copy_stage", {
                "data": base64.b64encode(data).decode("ascii"),
                "filename": tmp_src,
            }, become)
            if staged.get("failed"):
                raise _CopyActionError(
                    "failed to transfer file to %s: %s" % (tmp_src, staged.get("msg")))
            module_args = dict(
                (k, v) for k, v in args.items() if k not in ("content", "decrypt"))
            module_args.update({
                "src": staged["path"],
                "dest": dest,
                "_original_basename": source_rel,
                "follow": follow,
            })
            if not args.get("checksum"):
                module_args["checksum"] = local_checksum
            if lmode:
                module_args["mode"] = lmode
            try:
                module_return = self.run_module(_COPY_MODULE, module_args, become=become)
            finally:
                self._run_worker_operation(
                    "copy_cleanup", {"tmpdir": staged.get("tmpdir")}, become=become)
        else:
            if raw:
                return {"changed": False, "dest": dest, "src": source_display}
            if follow:
                nofollow = self._copy_remote_stat(dest_file, False, True, become)
                if nofollow.get("islnk") and "lnk_source" in nofollow:
                    dest = nofollow["lnk_source"]
            file_args = self._copy_real_file_args(task)
            module_args = dict(
                (k, v) for k, v in args.items() if k in file_args)
            module_args.update({
                "dest": dest,
                "_original_basename": source_rel,
                "recurse": False,
                "state": "file",
            })
            module_args.pop("src", None)
            if lmode:
                module_args["mode"] = lmode
            module_return = self.run_module(_FILE_MODULE, module_args, become=become)
        if not module_return.get("checksum"):
            module_return["checksum"] = local_checksum
        result.update(module_return)
        if result.get("failed"):
            return result
        if "path" in result and "dest" not in result:
            result["dest"] = result["path"]
        return result

    @staticmethod
    def _copy_real_file_args(task):
        """copy action REAL_FILE_ARGS, baked from the compiling ansible-core."""
        baked = task.get("_copy_file_args")
        if baked:
            return frozenset(baked)
        return _DEFAULT_REAL_FILE_ARGS

    def _copy_diff(self, task, destination, data, source_display,
                   from_content, become):
        """ActionBase._get_diff_data for an in-memory source."""
        max_size = task.get("_max_diff_size")
        if max_size is None:
            max_size = 104448
        diff = {}
        peek = self.run_module(
            _FILE_MODULE, {"path": destination, "_diff_peek": True}, become=become)
        if peek.get("failed", False):
            sys.stderr.write("[WARNING]: Failed to get diff between '%s' and '%s': %s\n"
                             % (os.path.basename(source_display), destination,
                                peek.get("msg", "")))
            return diff
        if peek.get("rc", 0) == 0:
            if peek.get("state") in (None, "absent"):
                diff["before"] = ""
            elif peek.get("appears_binary"):
                diff["dst_binary"] = 1
            elif peek.get("size") and max_size > 0 and peek["size"] > max_size:
                diff["dst_larger"] = max_size
            else:
                current = self._copy_op("copy_read", {"path": destination}, become)
                if "content" in current:
                    diff["before_header"] = destination
                    diff["before"] = base64.b64decode(current["content"]).decode(
                        "utf-8", "surrogateescape")
            if max_size > 0 and len(data) > max_size:
                diff["src_larger"] = max_size
            elif b"\x00" in data:
                diff["src_binary"] = 1
            else:
                inline_header = from_content and not task.get("_copy_inline_diff_source")
                diff["after_header"] = destination if inline_header else source_display
                diff["after"] = data.decode("utf-8", "surrogateescape")
        if task.get("no_log"):
            if "before" in diff:
                diff["before"] = ""
            if "after" in diff:
                diff["after"] = (" [[ Diff output has been hidden because "
                                 "'no_log: true' was specified for this result ]]\n")
        return diff

    def _visible_module_facts(self, facts):
        return {key: value for key, value in facts.items()
                if key not in self._play_var_names and key not in self._include_vars_layer
                and key not in self._set_fact_overrides and key not in self.extra_vars}

    def _delegated_fact_host(self, target, *, hostvars=None):
        if target not in _LOCALHOST_NAMES or (target == self.host and self._standalone_delegated_facts is not None):
            return target
        if hostvars is None:
            hostvars = self.vars.get("hostvars") or {}
        if isinstance(hostvars, _StandaloneHostVarsBinding):
            # A delegated write needs the actual authored host identities.
            hostvars = hostvars.resolve(self, self.ctx())
        if target in hostvars:
            if self._standalone_delegated_facts is None:
                entry = hostvars[target]
                return next((name for name in hostvars if name in _LOCALHOST_NAMES
                             and hostvars[name] is entry), target)
            if isinstance(hostvars, dict):
                entry = dict.__getitem__(hostvars, target)
                if isinstance(entry, _StandaloneHostFactBinding):
                    return entry.host
                if isinstance(entry, dict):
                    return next((name for name in hostvars if name in _LOCALHOST_NAMES
                                 and dict.get(hostvars, name) is entry), target)
            return target
        if self.host in _LOCALHOST_NAMES:
            return self.host
        return next((name for name in hostvars if name in _LOCALHOST_NAMES), target)

    def _store_delegated_host(self, hostvars, fact_host, previous, target, *, reserved=()):
        hostvars[fact_host] = target
        if fact_host in _LOCALHOST_NAMES:
            for alias in _LOCALHOST_NAMES:
                if (alias != self.host and alias not in reserved
                        and (alias not in hostvars or hostvars[alias] is previous)):
                    hostvars[alias] = target

    def _with_delegated_facts(self, hostvars, fact_host, facts, exposed, cacheable, *, include_aliases=True):
        hostvars = dict(hostvars or {})
        previous = hostvars.get(fact_host)
        target = dict(previous or {})
        target.update(exposed)
        if (cacheable and fact_host not in self._delegated_ansible_facts_overrides
                and "ansible_facts" not in self.extra_vars):
            cached = target.get("ansible_facts")
            target["ansible_facts"] = {
                **(cached if isinstance(cached, dict) else {}),
                **_normalized_facts(facts, preserve_local=True),
            }
        if include_aliases:
            self._store_delegated_host(hostvars, fact_host, previous, target)
        else:
            hostvars[fact_host] = target
        return hostvars

    def _refresh_standalone_delegated_hostvars(self):
        # Replay only explicit host entries. Tasks rebuild the local inventory entry.
        ctx = self.ctx({"hostvars": self.vars.get("hostvars") or {}})
        self.vars["hostvars"] = self._standalone_delegated_hostvars(ctx, dynamic=True)

    def _hostvars_for_scope(self, hostvars, ctx, *, default=None):
        if isinstance(hostvars, _StandaloneHostVarsBinding):
            return _StandaloneHostVarsBinding(hostvars.source, default=default), {}
        if self._standalone_delegated_facts and isinstance(hostvars, _LazyTplDict):
            # Resolve the local mapping, keeping its members lazy for the completed scope.
            raw = dict(dict.items(hostvars))
            current = self.templater.resolve_variable("hostvars", raw, ctx).get(self.host)
            if isinstance(current, dict) and current:
                return raw, dict(dict.items(current))
        else:
            raw = dict(hostvars) if isinstance(hostvars, dict) else {}
            current = raw.get(self.host)
        return raw, dict(current or default or {})

    def _set_hostvars_for_scope(self, ctx, hostvars, current):
        if isinstance(hostvars, _StandaloneHostVarsBinding):
            hostvars.current = current
        else:
            hostvars[self.host] = current
        ctx["hostvars"] = hostvars

    def _state_vars(self):
        if not self._standalone_delegated_facts:
            return self.vars
        hostvars = self.vars.get("hostvars")
        if isinstance(hostvars, _LazyTplDict):
            ctx = hostvars._render_ctx()
        else:
            ctx = self.ctx({"hostvars": hostvars or {}})
            hostvars = self._standalone_delegated_hostvars(ctx, dynamic=False)
            ctx["hostvars"] = hostvars
        active = set()
        bindings = (_StandaloneHostVarsBinding, _StandaloneHostFactBinding)

        def snapshot(value):
            if not isinstance(value, (dict, list, tuple, _SnapshotBinding) + bindings):
                return value
            key = id(value)
            if key in active:
                # A resolved alias can include the enclosing view. Keep the
                # binding's authored source at the back-reference.
                return snapshot(value.source) if isinstance(value, bindings) and isinstance(
                    value.source, (str, dict, list, tuple)) else None
            active.add(key)
            try:
                if isinstance(value, bindings):
                    return snapshot(value.resolve(self, ctx, snapshot=True))
                if isinstance(value, _SnapshotBinding):
                    return snapshot(value.source)
                if isinstance(value, dict):
                    return {name: snapshot(member) for name, member in dict.items(value)}
                if isinstance(value, list):
                    return [snapshot(member) for member in list.__iter__(value)]
                return tuple(snapshot(member) for member in tuple.__iter__(value))
            finally:
                active.remove(key)

        return {**self.vars, "hostvars": snapshot(hostvars)}

    def _standalone_delegated_hostvars(self, ctx, *, dynamic):
        source = ctx["hostvars"]
        if isinstance(source, str):
            return _StandaloneHostVarsBinding(source)
        if isinstance(source, _StandaloneHostVarsBinding):
            return source
        return _LazyTplDict(self._overlay_standalone_delegated_hostvars(source), self, ctx, dynamic=dynamic)

    def _overlay_standalone_delegated_hostvars(self, source):
        # Read the raw bindings, then let the lazy view template untouched
        # inventory members in whichever play or task reads them.
        hostvars = dict(dict.items(source)) if isinstance(source, dict) else {}
        for fact_host, writes in self._standalone_delegated_facts.items():
            previous = hostvars.get(fact_host)
            entry = previous.source if isinstance(previous, _StandaloneHostFactBinding) else previous
            target = _StandaloneHostFactBinding(fact_host, entry, writes,
                                                fact_host not in self._delegated_ansible_facts_overrides)
            self._store_delegated_host(hostvars, fact_host, previous, target,
                                       reserved=self._standalone_delegated_facts)
        return hostvars

    def _absorb_facts(self, task, res, fact_host=None, *, rescue_overrides=None, no_log=False,
                      fact_host_present=None):
        refreshed_vars = res.pop("_ansiroll_vars", None)
        if isinstance(refreshed_vars, dict):
            self.vars.update(refreshed_vars)
        facts = res.get("ansible_facts")
        if isinstance(facts, _IncludedVars):
            self._include_vars_layer.update(facts)
            for key, value in facts.items():
                if key not in self.extra_vars and key not in self._set_fact_overrides:
                    self.vars[key] = value
        elif isinstance(facts, dict):
            # Facts are module output: never templated (Ansible marks them unsafe).
            facts = _mark_unsafe(facts)
            short_action = str(task.get("action") or "").rsplit(".", 1)[-1]
            if fact_host is not None and fact_host != self.host:
                hostvars = self.vars.get("hostvars") or {}
                if fact_host not in _LOCALHOST_NAMES:
                    if fact_host_present is None:
                        if isinstance(hostvars, _StandaloneHostVarsBinding):
                            hostvars = hostvars.resolve(self, self.ctx())
                        fact_host_present = fact_host in hostvars
                    if not fact_host_present:
                        return
                exposed = {key: value for key, value in facts.items() if key not in self.extra_vars}
                if "ansible_facts" in exposed:
                    self._delegated_ansible_facts_overrides.add(fact_host)
                cacheable = res.get("_ansible_facts_cacheable")
                if self._standalone_delegated_facts is None:
                    self.vars["hostvars"] = self._with_delegated_facts(hostvars, fact_host, facts, exposed, cacheable)
                else:
                    self._standalone_delegated_facts = self._with_delegated_facts(
                        self._standalone_delegated_facts, fact_host, facts, exposed, cacheable,
                        include_aliases=False)
                    self._refresh_standalone_delegated_hostvars()
                return
            if short_action == "set_fact":
                self.vars.update(facts)
                self._set_fact_overrides.update(facts)
                if rescue_overrides is not None:
                    writes = {name: facts[name] for name in _RESCUE_FACT_NAMES & facts.keys()}
                    if writes:
                        rescue_overrides.append((writes, no_log, bool(res.get("_ansible_facts_cacheable"))))
                if not res.get("_ansible_facts_cacheable"):
                    self.vars.setdefault("ansible_facts", {})
                    if self._standalone_host_state is not None:
                        self._standalone_host_state.setdefault("ansible_facts", {})
                    return
            elif short_action == "include_vars":
                self.vars.update(facts)
                self._include_vars_layer.update(facts)
            else:
                self._module_fact_layer.update(facts)
                self.vars.update(self._visible_module_facts(facts))
            # The `ansible_facts` magic var holds facts without the ansible_
            # prefix ('fqdn' in ansible_facts), unlike the injected top-level
            # ansible_* vars.
            normalized = _normalized_facts(facts, preserve_local=short_action == "set_fact")
            existing = self.vars.get("ansible_facts")
            if not isinstance(existing, dict):
                existing = self.vars["ansible_facts"] = {}
            existing.update(normalized)
            if self._standalone_host_state is not None:
                saved = self._standalone_host_state.get("ansible_facts")
                self._standalone_host_state["ansible_facts"] = {
                    **(saved if isinstance(saved, dict) else {}), **normalized,
                }
                written = self._set_fact_overrides.get("ansible_facts")
                if short_action == "setup" and isinstance(written, dict):
                    self._set_fact_overrides["ansible_facts"] = {**written, **normalized}

    def _notification_names(self, task, ctx):
        with self._strict_vars():
            rendered = _fail_on_undef(self.template(task.get("notify"), ctx, strict=True))
        values = rendered if isinstance(rendered, list) else [rendered]
        names = []
        for value in values:
            names.extend(value if isinstance(value, list) else [value])
        return [name for name in names if name is not None and name != _OMIT]

    def _queue_notify(self, names):
        for name in names:
            matches = self._handlers_for(name)
            if not matches:
                message = (
                    "The requested handler '%s' was not found in either the main "
                    "handlers list nor in the listening handlers list" % _as_text(name)
                )
                if self._error_on_missing_handler:
                    raise MissingHandler(message)
                self.on_warning(message)
            elif self._flushing or not _core_at_least(2, 15):
                # Older cores bind when notified. Newer cores also bind
                # immediately during a flush so forward notifications can
                # run in the same pass.
                self._notified_handlers.update(matches)
            elif name not in self.notified:
                self.notified.append(name)

    # ---- handlers --------------------------------------------------------
    def _add_handlers(self, handlers, scope, become):
        for _, block in groupby(handlers, key=lambda handler: handler.get("handler_block")):
            start = len(self.handlers)
            self.handlers.extend((handler, scope, become) for handler in block)
            self._handler_blocks.append(range(start, len(self.handlers)))

    def _handler_scope(self, handler, scope):
        params = scope.get(_INCLUDE_PARAMS_KEY)
        block_vars = handler.get("handler_block_vars")
        if not (params or block_vars):
            return scope
        ctx = dict(handler.get("role_defaults") or {})
        ctx.update(self._task_host_vars())
        ctx.update(handler.get("role_vars") or {})
        ctx.update(scope)
        higher = self._layered_ctx({}, role_params=handler.get("role_params"))
        if block_vars:
            scoped = self.template_vars(block_vars, ctx, higher_vars=higher)
            scope = dict(scope, **scoped)
            ctx.update(scoped)
        ctx.update(handler.get("vars") or {})
        ctx.update(higher)
        ctx.setdefault("omit", _OMIT)
        ctx.setdefault("hostvars", {self.host: ctx})
        ctx.setdefault("vars", ctx)
        if not params:
            return scope
        return _with_high_vars(scope, self.template_vars(params, ctx, higher_vars=self.extra_vars,
                                                        defer=_core_at_least(2, 19)))

    def _handlers_for(self, notification):
        """Indexes of the handlers a notification targets.

        Search the newest blocks first, in declaration order within each block.
        Also match listeners, deduplicated by handler name on modern cores.
        """
        def names(index):
            if index in self._handler_names:
                return self._handler_names[index]
            handler, scope, _ = self.handlers[index]
            values = handler.get("handler_names")
            if values is None:
                values = [handler["name"]] if handler.get("name") else []
            if values and handler.get("handler_name_trusted", True) and _looks_templated(values[0]):
                raw_name = values[0]
                ctx = dict(handler.get("handler_name_vars") or {})
                ctx.update(scope.get(_INCLUDE_PARAMS_KEY) or {})
                ctx.update(self.extra_vars)
                ctx.setdefault("omit", _OMIT)
                for key in ("__ansiroll_controller_env", "__ansiroll_controller_config"):
                    ctx[key] = self.vars.get(key) or {}
                hostvars, current = self._hostvars_for_scope(self.vars.get("hostvars"), ctx,
                                                            default=self._initial_host_vars)
                current.pop("hostvars", None)
                current.update(self._module_fact_layer)
                current.update(self._include_vars_layer)
                current.update(self._set_fact_overrides)
                current.update(self.extra_vars)
                self._set_hostvars_for_scope(ctx, hostvars, current)
                ctx["vars"] = _HandlerNameVars(ctx, self, ctx)
                try:
                    with self._strict_vars():
                        rendered = _fail_on_undef(self.template(raw_name, ctx, strict=True))
                except Exception as ex:
                    # Through 2.11 an undefined name aborts notification lookup.
                    if (isinstance(ex, jinja2.UndefinedError)
                            and _core_at_least(2, 10) and not _core_at_least(2, 12)):
                        raise MissingHandler(str(ex))
                    if not handler.get("listen"):
                        self.on_warning("Handler %r is unusable because its name could not be templated: %s"
                                        % (raw_name, ex))
                    return []
                # The loader builds qualified aliases by prefixing the raw name.
                # Rendering the name once keeps all aliases tied to the same lookup.
                values = [rendered] + [alias[:-len(raw_name)] + _as_text(rendered)
                                       for alias in values[1:]]
            self._handler_names[index] = values
            return values

        found = []
        indexes = [idx for block in reversed(self._handler_blocks) for idx in block]
        for idx in indexes:
            if notification in names(idx):
                found.append(idx)
                break
        seen = set()
        modern = _core_at_least(2, 15)
        listener_indexes = indexes if modern else range(len(self.handlers))
        for idx in listener_indexes:
            handler, _, _ = self.handlers[idx]
            if notification in (handler.get("listen") or []):
                if modern:
                    cached = self._handler_names.get(idx)
                    own = cached[0] if cached else handler.get("name")
                    if own and own in seen:
                        continue
                    seen.add(own)
                found.append(idx)
        return found

    def flush_handlers(self):
        for name in self.notified:
            self._notified_handlers.update(self._handlers_for(name))
        self.notified = []
        if not self._notified_handlers:
            return
        # Handlers run in definition order (PlayIterator HANDLERS state); a
        # failing handler fails the host and ends the flush.
        self._flushing = True
        try:
            idx = 0
            while idx < len(self.handlers):
                if idx in self._notified_handlers:
                    self._notified_handlers.discard(idx)
                    handler, scope, become = self.handlers[idx]
                    scope = self._handler_scope(handler, scope)
                    cached = self._handler_names.get(idx)
                    name = _as_text(cached[0]) if cached else handler.get("name")
                    invocation = dict(handler, name=name, _literal_handler_name=True)
                    self.run_nodes([invocation], scope, become or self._play_become)
                idx += 1
        except TaskFailed as ex:
            # In 2.14 a failed HANDLERS state goes straight to COMPLETE.
            # 2.15+ returns to the block containing the flush first.
            if _core_at_least(2, 14) and not _core_at_least(2, 15):
                ex.ends_play = True
            raise
        finally:
            self._flushing = False

    # ---- facts -----------------------------------------------------------
    def _gather_timeout_for_run(self, timeout, template, setup_ctx, vars_files=None, blocked_inputs=()):
        if not template:
            return timeout
        role_exports = template.get("role_exports") or ()
        if isinstance(role_exports, dict):
            role_exports = (role_exports,)
        config = setup_ctx.get("__ansiroll_controller_config", {})
        merge_hashes = config.get("DEFAULT_HASH_BEHAVIOUR") == "merge"
        blocked = dict(blocked_inputs)
        for layer in (*role_exports, self.extra_vars):
            _clear_vars_file_blocks(blocked, layer, merge_hashes)
        overrides = self.extra_vars.keys() | (vars_files or {}).keys() | blocked.keys()
        wildcard = template.get("controller_wildcard")
        relevant = overrides if wildcard or template.get("computed_vars") else overrides.intersection(template["names"])
        if not (template.get("required") or template.get("file_names") or relevant):
            return timeout
        play_vars = template.get("play_vars") if vars_files is None else vars_files
        defaults = template.get("timeout_defaults") if vars_files is None else None
        merged_vars = _f_combine(defaults, template["vars"], play_vars, *role_exports,
                                 self.extra_vars, recursive=merge_hashes)
        scope = self.ctx(merged_vars, base={
            "__ansiroll_controller_config": config,
            "__ansiroll_lazy_selector_members": True,
        })
        error = ("gather_timeout requires a controller template that cannot be rendered before setup; "
                 "make its vars files and lookup inputs resolvable at compile time")
        if "controller_inputs" in template:
            compiled = template["controller_inputs"]
            paths = {(key, tuple(path)) for key, path in template.get(
                "controller_paths", [(key, ()) for key in template["names"]])}
            if wildcard:
                paths.update((key, ()) for key in overrides)
            if not _vars_file_reads_blocked(blocked, paths) and all(
                _same_vars_input(_vars_input_at(scope, key, path), _vars_input_at(compiled, key, path))
                for key, path in paths
            ):
                return timeout
            if "source" not in template:
                raise ValueError(error)
        paths = set()
        inputs = self._pre_setup_template_inputs(template["source"], scope, paths=paths)
        if inputs is None or _vars_file_reads_blocked(blocked, paths):
            raise ValueError(error)
        value = _fail_on_undef(self.template(template["source"], scope, strict=True))
        if value == _OMIT:
            return template["omit_default"]
        if value is None:
            if not _legacy_non_native(scope):
                return None
            # Legacy Ansible returns a bare null variable directly. Other
            # expressions that yield null render as an empty, invalid timeout.
            bare = re.fullmatch(r"\{\{\s*(\w+)\s*\}\}", template["source"])
            if not (bare and bare.group(1) in scope and scope[bare.group(1)] is None):
                raise ValueError("gather_timeout must be an integer")
            value = template.get("null_representation")
            if value is None:
                return None
        if _core_at_least(2, 18) and not isinstance(value, int):
            value = Decimal(value)
            if not value.is_finite() or value != value.to_integral_value():
                raise ValueError("gather_timeout must be an integer")
        return int(value)

    def _check_setup_default_dependencies(self, value, ctx, blocked, *, mapping_shape=False):
        if not blocked:
            return
        for source, _, _ in _selector_template_sources(value, legacy_setup=_LEGACY_SETUP_TEMPLATE in ctx):
            paths = set()
            inputs = self._pre_setup_template_inputs(
                source, ctx, selector=True, paths=paths, setup_lookups=True, mapping_shape=mapping_shape,
                blocked_inputs=blocked)
            if inputs is None or _vars_file_reads_blocked(blocked, paths):
                raise ValueError("setup module defaults require a vars file that cannot be selected before setup")

    def _render_setup_defaults(self, layers, explicit_args, ctx, blocked, *, final_setup=False,
                               legacy_defaults=None):
        if legacy_defaults:
            # Legacy Core templates the whole defaults map before selecting an action.
            self._check_setup_default_dependencies(legacy_defaults, ctx, blocked)
            rendered = self.template(legacy_defaults, ctx, strict=True, fail_fast=True)
            layers = [rendered[key] for key in layers or ()]
        defaults = {}
        modern = _core_at_least(2, 19)
        for entry in layers or ():
            if isinstance(entry, str) and not legacy_defaults:
                self._check_setup_default_dependencies(entry, ctx, blocked, mapping_shape=modern)
                entry = self.templater.render_string(entry, ctx, strict=True)
                if isinstance(entry, _LazyTplDict):
                    entry = entry._raw
            if _is_undef(entry):
                _fail_on_undef(entry)
            if not isinstance(entry, dict) or set(entry) == {"__ansiroll_unsafe__"}:
                raise ValueError("setup module defaults must resolve to a dictionary")
            if not modern and not legacy_defaults:
                self._check_setup_default_dependencies(entry, ctx, blocked)
                entry = _fail_on_undef(self.template(entry, ctx, strict=True))
            defaults.update(entry)
        inherited = {key: value for key, value in defaults.items() if key not in explicit_args}
        if modern:
            self._check_setup_default_dependencies(inherited, ctx, blocked)
            return _setup_omit(self.template(inherited, ctx, strict=True))
        # Legacy Core removes omit before the setup action applies its own defaults.
        return inherited if final_setup else _setup_omit(inherited)

    def gather_facts(self, environment=None, become=False, become_user=None,
                     fact_schema=None, ignore_errors=None, ctx=None, when=None, no_log=False,
                     gather_timeout=None, timeout_template=None, timeout_vars=None, blocked_timeout_inputs=(),
                     setup_options=None, setup_defaults=None, gather_defaults=None, option_contexts=None,
                     legacy_defaults=None):
        # Reported as a task so the recap matches Ansible's "Gathering Facts".
        node = {"name": "Gathering Facts", "action": "gather_facts",
                "uuid": "__gather_facts__", "runtime_id": "__gather_facts__",
                "when": when, "ignore_errors": ignore_errors, "no_log": bool(no_log)}
        if ctx is None:
            ctx = self.ctx()
        self.emit_start(node)
        blocked, ignore = self._task_gate(node, ctx)
        if blocked is not None:
            self.emit(node, _status_of(blocked), blocked, ignored=ignore)
            if blocked.get("skipped"):
                self._tally("skipped")
                return True
            if ignore:
                self._tally("ok")
                self._tally("ignored")
                return True
            self._tally("failures")
            return False
        inherited_become_user = self.become_user
        try:
            if become_user:
                self.become_user = _as_text(self.template(become_user, ctx))
            self._module_env = self._task_environment(
                {"environment": environment}, ctx)
            has_module_defaults = bool(setup_defaults or gather_defaults or legacy_defaults)
            if self.gather_setup_fn is not None and (setup_options or has_module_defaults):
                controller_setup = self.gather_setup_fn()
                if controller_setup["error"] is not None:
                    raise ValueError(controller_setup["error"])
                setup_args = controller_setup["options"]
                # Older gather tasks carry setup's default values even when
                # the only authored argument resolves to omit.
                if (not _core_at_least(2, 13) and gather_timeout is None and not timeout_template
                        and "gather_subset" not in (setup_options or {}) and not (setup_defaults or gather_defaults)
                        and setup_args in ({"gather_subset": ["all"]},
                                           {"gather_subset": ["all"], "gather_timeout": 10})):
                    setup_args = {}
            else:
                authored_options = dict(setup_options or {})
                if not _core_at_least(2, 13) and not authored_options.get("fact_path"):
                    authored_options.pop("fact_path", None)
                resolved_options = {}
                for key, value in authored_options.items():
                    scope, blocks = (option_contexts or {}).get(key, (ctx, ()))
                    if blocks:
                        for source, _, _ in _selector_template_sources(value):
                            paths = set()
                            inputs = self._pre_setup_template_inputs(
                                source, scope, selector=True, paths=paths, setup_lookups=True, blocked_inputs=blocks)
                            if inputs is None or _vars_file_reads_blocked(blocks, paths):
                                raise ValueError("%s requires a vars file that cannot be selected before setup" % key)
                    resolved_options[key] = self.template(value, scope, strict=True)
                if not _core_at_least(2, 18) and resolved_options.get("gather_subset") == _OMIT:
                    config = ctx.get("__ansiroll_controller_config", {})
                    resolved_options["gather_subset"] = config.get("DEFAULT_GATHER_SUBSET", ["all"])
                setup_args = _setup_omit(resolved_options)
                subset = setup_args.get("gather_subset")
                if subset is not None:
                    if not isinstance(subset, list):
                        subset = [subset]
                    if not all(isinstance(item, str) for item in subset):
                        raise ValueError("gather_subset items must be strings")
                    setup_args["gather_subset"] = subset
                gather_timeout = self._gather_timeout_for_run(
                    gather_timeout, timeout_template, ctx, timeout_vars, blocked_timeout_inputs)
                if gather_timeout is not None and (gather_timeout or _core_at_least(2, 13)):
                    setup_args["gather_timeout"] = gather_timeout
                if has_module_defaults:
                    defaults_ctx, defaults_blocks = (option_contexts or {}).get("fact_path", (ctx, ()))
                    if legacy_defaults:
                        defaults_ctx = {**defaults_ctx, _LEGACY_SETUP_TEMPLATE: set()}
                    gather_args = {**setup_args, **{key: value for key, value in resolved_options.items() if value == _OMIT}}
                    setup_args.update(self._render_setup_defaults(
                        gather_defaults, gather_args, defaults_ctx, defaults_blocks, legacy_defaults=legacy_defaults))
                    setup_args.pop("parallel", None)
                setup_args = {key: value for key, value in setup_args.items() if value is not None}
                if setup_defaults or legacy_defaults:
                    setup_args.update(self._render_setup_defaults(
                        setup_defaults, setup_args, defaults_ctx, defaults_blocks, final_setup=True,
                        legacy_defaults=legacy_defaults))
            fast_facts = os.environ.get("ANSIROLL_FAST_FACTS", "").lower()
            if not setup_args and fast_facts in ("1", "true", "yes", "on"):
                from ansiroll.accelerated_modules import facts
                from ansiroll.accelerated_modules.environment import module_environment
                started = time.monotonic()
                with module_environment(self._module_env):
                    res = facts.run(fact_schema=fact_schema)
                provenance = {
                    "mode": "native-agent",
                    "reason": "accelerated facts",
                }
                if self.profile and not res.get("_ansiroll_fallback"):
                    elapsed = time.monotonic() - started
                    fact_profile = {
                        "action": "ansible.builtin.setup",
                        "module": "accelerated.setup",
                        "worker_cached": True,
                        "worker_run": elapsed,
                        "worker_total": elapsed,
                    }
                    self._record_profile(fact_profile)
                    res["_ansiroll_profile"] = fact_profile
                if res.get("_ansiroll_fallback"):
                    provenance = {"mode": "real-ansiballz"}
                    res = self.run_module("ansible.builtin.setup", {}, become=become)
            else:
                provenance = {"mode": "real-ansiballz"}
                res = self.run_module("ansible.builtin.setup", setup_args, become=become)
        except Exception as ex:
            provenance = {"mode": "native-agent"}
            res = {"failed": True, "changed": False,
                   "msg": "ansiroll: fact gathering raised %s: %s"
                          % (type(ex).__name__, ex)}
        finally:
            self._module_env = None
            self.become_user = inherited_become_user
        self._task_provenance[id(node)] = provenance
        if not isinstance(res, dict) or res.get("failed"):
            # Like Ansible, a failed setup is a fatal task failure for the host.
            if not isinstance(res, dict):
                res = {"failed": True, "changed": False,
                       "msg": "ansiroll: fact gathering returned no result"}
            res.setdefault("changed", False)
            if ignore:
                self.emit(node, "failed", res, ignored=True)
                self._tally("ok")
                self._tally("ignored")
                return True
            self.emit(node, "failed", res)
            self._tally("failures")
            return False
        if isinstance(res.get("ansible_facts"), dict):
            res["ansible_facts"]["_ansible_facts_gathered"] = True
        self._absorb_facts({"action": "setup"}, res)
        self._facts_gathered = True
        res["_ansible_verbose_override"] = True
        self.emit(node, "ok", res if self.on_result else {"changed": False})
        self._tally("ok")
        return True

    # ---- module execution ------------------------------------------------
    def cleanup(self):
        self._close_workers()

    def _asset_bytes(self, marker):
        if isinstance(marker, dict) and "__ansiroll_source_error__" in marker:
            raise RuntimeError(marker["__ansiroll_source_error__"])
        if not (isinstance(marker, dict)
                and set(marker) == {"__ansiroll_asset__"}):
            if isinstance(marker, bytes):
                return marker
            return marker.encode("utf-8", "surrogateescape")
        digest = marker["__ansiroll_asset__"]
        if self.resource_reader is None:
            raise RuntimeError("ansiroll: no resource bundle is available for asset %s" % digest)
        try:
            data = self.resource_reader("assets/" + digest)
        except Exception as ex:
            raise RuntimeError("ansiroll: embedded asset %s is missing: %s" % (digest, ex))
        actual = hashlib.sha256(data).hexdigest()
        if actual != digest:
            raise RuntimeError("ansiroll: embedded asset %s failed its digest check" % digest)
        return data

    def _asset_text(self, marker):
        if isinstance(marker, dict) and set(marker) in ({"__ansiroll_asset__"}, {"__ansiroll_source_error__"}):
            return self._asset_bytes(marker).decode("utf-8", "surrogateescape")
        return marker

    def _module_params(self, args):
        module_args = dict(args)
        module_args["_ansible_check_mode"] = bool(self.check_mode)
        module_args["_ansible_diff"] = bool(self.diff_mode)
        return json.dumps({"ANSIBLE_MODULE_ARGS": module_args})

    def run_module(self, action, args, become=False):
        meta = self.modules.get(action)
        if meta is None:
            return {"failed": True, "changed": False,
                    "msg": "ansiroll: module %r was not embedded" % action}
        params = self._module_params(args)
        # Modules run in the persistent forking worker (in-memory, decode-once).
        # If the worker DIES (OOM / bug / sudo failure), the task's outcome is
        # unknown -- so we fail loudly rather than silently retrying (which could
        # double-apply a non-idempotent change) or silently switching engines. A
        # fresh worker is started for the next task, so a one-off crash doesn't
        # poison the rest of the play.
        try:
            return self._run_via_worker(meta, params, become, action)
        except Exception as ex:
            detail = self._worker_stderr(bool(become))
            self._close_workers()
            return _ExecutorResult({
                "failed": True, "changed": False,
                "msg": ("ansiroll: module execution worker died before returning a "
                        "result for %s (%s); task outcome is unknown%s"
                        % (meta["module_fqn"], ex, (": " + detail) if detail else "")),
                "module_stderr": detail,
                "_ansiroll_unknown_outcome": True,
            }, ("module_stderr",))

    # ---- persistent worker -------------------------------------------------
    def _run_via_worker(self, meta, params, become, action):
        started = time.monotonic()
        w = self._get_worker(bool(become))
        fqn = meta["module_fqn"]
        profile = meta.get("profile", "legacy")
        loaded = fqn in w["loaded"]
        load_time = 0.0
        if fqn not in w["loaded"]:
            load_started = time.monotonic()
            req = {"op": "load", "fqn": fqn, "profile": profile}
            if self.module_bundle is None:
                req["zip"] = meta["zip"]
            self._frame_send(w["proc"], req)
            ack = self._frame_recv(w["proc"])
            if not isinstance(ack, dict) or not ack.get("ok"):
                raise RuntimeError("worker load failed: %r" % (ack,))
            w["loaded"].add(fqn)
            load_time = time.monotonic() - load_started
        run_started = time.monotonic()
        request = {"op": "run", "fqn": fqn, "params": params,
                   "profile": profile, "env": self._module_env}
        self._send_worker_request(w["proc"], request, self._module_source_bytes)
        resp = self._frame_recv(w["proc"])
        if resp is None:
            raise RuntimeError("worker closed unexpectedly")
        run_time = time.monotonic() - run_started
        result = _parse_output(resp.get("out", ""), resp.get("err", ""), resp.get("rc", 0))
        if self.profile:
            profile_data = {
                "action": action,
                "module": fqn,
                "worker_load": load_time,
                "worker_cached": loaded,
                "worker_run": run_time,
                "worker_total": time.monotonic() - started,
                "worker_identity": w.get("identity"),
            }
            self._record_profile(profile_data)
            result["_ansiroll_profile"] = profile_data
        return result

    def _run_async_via_worker(self, meta, params, become, env, time_limit, version,
                              poll_before_timeout):
        w = self._get_worker(bool(become))
        fqn = meta["module_fqn"]
        profile = meta.get("profile", "legacy")
        if fqn not in w["loaded"]:
            req = {"op": "load", "fqn": fqn, "profile": profile}
            if self.module_bundle is None:
                req["zip"] = meta["zip"]
            self._frame_send(w["proc"], req)
            ack = self._frame_recv(w["proc"])
            if not isinstance(ack, dict) or not ack.get("ok"):
                raise RuntimeError("worker load failed: %r" % (ack,))
            w["loaded"].add(fqn)
        request = {"op": "async_run", "fqn": fqn,
                   "params": params, "profile": profile, "env": env,
                   "time_limit": time_limit, "version": version,
                   "poll_before_timeout": poll_before_timeout}
        self._send_worker_request(w["proc"], request, self._module_source_bytes)
        ack = self._frame_recv(w["proc"])
        if not isinstance(ack, dict) or ack.get("error"):
            raise RuntimeError("worker async failed: %r" % (ack,))
        return ack

    def _needs_become(self, become):
        """Whether sudo changes the effective UID for this task."""
        if not become:
            return False
        target = str(self.become_user or "root")
        cached = self._become_required_cache.get(target)
        if cached is not None:
            return cached
        try:
            numeric = target[1:] if target.startswith("#") else target
            if numeric.isdigit():
                target_uid = int(numeric)
            else:
                import pwd
                target_uid = pwd.getpwnam(target).pw_uid
            required = target_uid != os.geteuid()
        except Exception:
            # Unknown names must still go through sudo so it can report the
            # authoritative error instead of silently running as the wrong user.
            required = True
        self._become_required_cache[target] = required
        return required

    def _get_worker(self, become):
        become = self._needs_become(become)
        key = (True, self.become_user) if become else False
        w = self._workers.get(key)
        if w:
            if w["proc"].poll() is None:
                return w
            self._stop_worker(self._workers.pop(key))
        startup_started = time.monotonic()
        worker_code = _worker_source()
        cmd = [self.python, "-c", worker_code]
        if become:
            if self.become_password:
                # Authenticate through a separate process. If sudo has a valid
                # timestamp it will not consume stdin; writing the password to
                # the worker's stdin in that case corrupts the framed protocol
                # (the password's first four bytes look like a huge frame size).
                auth_started = time.monotonic()
                auth = subprocess.run(
                    ["sudo", "-S", "-p", "", "-u", self.become_user, "-v"],
                    input=self.become_password + "\n",
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    universal_newlines=True,
                )
                if auth.returncode != 0:
                    raise RuntimeError(
                        "sudo authentication failed for %s: %s"
                        % (self.become_user, (auth.stderr or auth.stdout or "").strip())
                    )
                self.engine_profile["worker_auth"] += (
                    time.monotonic() - auth_started
                )
            cmd = ["sudo", "-n", "-u", self.become_user,
                   self.python, "-c", worker_code]
        spawn_started = time.monotonic()
        proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, bufsize=0)
        self.engine_profile["worker_spawn"] += time.monotonic() - spawn_started
        identity = "sudo:%s" % self.become_user if become else "current-user"
        w = {"proc": proc, "loaded": set(), "identity": identity}
        try:
            proc._ansiroll_stderr = _WorkerStderr(proc)
        except BaseException:
            self._stop_worker(w)
            raise
        self._workers[key] = w
        bundle_started = time.monotonic()
        if self.module_bundle is not None:
            bundle_bytes = self.module_bundle
            self._frame_send(proc, {
                "op": "bundle", "size": len(bundle_bytes),
            })
            self._write_all(proc, bundle_bytes)
            ack = self._frame_recv(proc)
            if not isinstance(ack, dict) or not ack.get("ok"):
                raise RuntimeError("worker raw bundle load failed: %r" % (ack,))
        self.engine_profile["worker_bundle"] += time.monotonic() - bundle_started
        self.engine_profile["workers_started"] += 1
        identities = self.engine_profile.setdefault("worker_identities", {})
        identities[identity] = identities.get(identity, 0) + 1
        self.engine_profile["worker_startup"] += time.monotonic() - startup_started
        return w

    def _worker_stderr(self, become):
        """Return up to the last 64 KiB of worker diagnostics."""
        become = self._needs_become(become)
        key = (True, self.become_user) if become else False
        w = self._workers.get(key)
        if not w:
            return ""
        try:
            return w["proc"]._ansiroll_stderr.read()
        except OSError:
            return ""

    def _frame_send(self, proc, obj):
        b = json.dumps(obj).encode("utf-8")
        self._write_all(proc, struct.pack(">I", len(b)) + b)

    @staticmethod
    def _write_all(proc, data):
        # The worker pipes are unbuffered (bufsize=0): write() may be short.
        view = memoryview(data)
        diagnostics = getattr(proc, "_ansiroll_stderr", None)
        while view:
            if diagnostics is not None:
                diagnostics.wait(proc.stdin, selectors.EVENT_WRITE)
            written = proc.stdin.write(view)
            if not written:
                raise OSError("worker request write made no progress")
            view = view[written:]
        proc.stdin.flush()

    def _send_worker_request(self, proc, request, source=None):
        if source is None:
            self._frame_send(proc, request)
            return
        request = dict(request)
        request["source_size"] = len(source)
        self._frame_send(proc, request)
        self._write_all(proc, source)

    def _frame_recv(self, proc):
        diagnostics = getattr(proc, "_ansiroll_stderr", None)
        head = self._readn(proc.stdout, 4, diagnostics)
        if not head:
            return None
        (n,) = struct.unpack(">I", head)
        body = self._readn(proc.stdout, n, diagnostics)
        if body is None:
            return None
        return json.loads(body.decode("utf-8"))

    @staticmethod
    def _readn(stream, n, diagnostics=None):
        chunks = []
        got = 0
        while got < n:
            if diagnostics is not None:
                diagnostics.wait(stream, selectors.EVENT_READ)
            c = stream.read(n - got)
            if not c:
                return None
            chunks.append(c)
            got += len(c)
        return b"".join(chunks)

    def _stop_worker(self, worker):
        proc = worker["proc"]
        # EOF ends the worker's request loop. Closing avoids waiting for a
        # worker whose request pipe is full.
        proc.stdin.close()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
            proc.wait()
        finally:
            proc.stdout.close()
            capture = getattr(proc, "_ansiroll_stderr", None)
            if capture is not None:
                capture.close()
            else:
                proc.stderr.close()

    def _close_workers(self):
        for worker in self._workers.values():
            self._stop_worker(worker)
        self._workers = {}


_COPY_MODULE = "ansible.builtin.copy"
_FILE_MODULE = "ansible.builtin.file"
# Template action options that are not passed on to the copy action.
_TEMPLATE_ONLY_ARGS = (
    "newline_sequence", "block_start_string", "block_end_string",
    "variable_start_string", "variable_end_string", "comment_start_string",
    "comment_end_string", "trim_blocks", "lstrip_blocks", "output_encoding",
)
# ansible-core 2.21 plugins/action/copy.py REAL_FILE_ARGS; compiled tasks
# carry the compiling ansible-core's own set in ``_copy_file_args``.
_DEFAULT_REAL_FILE_ARGS = frozenset((
    "mode", "owner", "group", "seuser", "serole", "selevel", "setype",
    "attributes", "unsafe_writes", "state", "path", "_original_basename",
    "recurse", "force", "_diff_peek", "src",
))


def _template_task_only_args():
    if _core_at_least(2, 11):
        return _TEMPLATE_ONLY_ARGS
    return tuple(key for key in _TEMPLATE_ONLY_ARGS if key not in ("comment_start_string", "comment_end_string"))


def _template_file_options(source, args, warn):
    import ast

    options = {"trim_blocks": _boolean(args.get("trim_blocks", True)),
               "lstrip_blocks": _boolean(args.get("lstrip_blocks", False))}
    modern = _core_at_least(2, 19)
    for key in _template_task_only_args():
        if key.endswith(("_start_string", "_end_string")) and key in args:
            value = args[key]
            if value is None and not modern:
                continue
            if not isinstance(value, (str, int, float, bool)):
                raise ValueError("%s is expected to be a string" % key)
            options[key] = str(value)
    if _core_at_least(2, 15):
        # Legacy Core validates task overrides when creating the Jinja overlay.
        # Inline headers are applied afterward and bypass that check.
        variable = options.get("variable_start_string", "{{")
        block = options.get("block_start_string", "{%")
        comment = options.get("comment_start_string", "{#")
        if variable in (block, comment) or modern and block == comment:
            raise ValueError("block, variable and comment start strings must be different")
    has_header = source.startswith("#jinja2:")
    if has_header:
        header, delimiter, source = source.partition("\n")
        if not delimiter:
            raise ValueError("missing newline after #jinja2 override")
        overrides = {}
        nullable = ("line_statement_prefix", "line_comment_prefix")
        booleans = ("trim_blocks", "lstrip_blocks", "keep_trailing_newline")
        for entry in header[len("#jinja2:"):].split(","):
            key, value = entry.split(":", 1)
            key = key.strip()
            if key not in _TEMPLATE_ONLY_ARGS[:-3] + booleans + nullable:
                if modern:
                    raise ValueError("invalid #jinja2 override %r" % key)
                warn("Could not find Jinja2 environment setting to override: %r" % key)
                continue
            overrides[key] = ast.literal_eval(value.strip())
        if modern:
            for key, value in overrides.items():
                expected = bool if key in booleans else str
                if value is None and key in nullable:
                    continue
                if not isinstance(value, expected) or (key == "newline_sequence" and value not in ("\n", "\r", "\r\n")):
                    raise ValueError("invalid value for #jinja2 override %r: %r" % (key, value))
        options.update(overrides)
    return source, tuple(sorted(options.items())), has_header


class _CopyActionError(Exception):
    pass


def _ansible_bool(value):
    """ansible.module_utils.parsing.convert_bool.boolean(value, strict=False)."""
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        value = value.lower().strip()
    return value in ("y", "yes", "on", "1", "true", "t", 1, 1.0)


def _random_suffix():
    import random
    import string
    chars = string.ascii_lowercase + string.digits
    return "".join(random.choice(chars) for _ in range(8))


def _tempfile_dir():
    import tempfile
    return tempfile.gettempdir()


def _parse_output(out, err, rc):
    out = out or ""
    try:
        return _normalize_module_result(json.loads(out))
    except Exception:
        pass
    # Modules sometimes emit leading noise; recover the JSON object.
    start = out.find("{")
    end = out.rfind("}")
    if start != -1 and end != -1 and end > start:
        try:
            return _normalize_module_result(json.loads(out[start:end + 1]))
        except Exception:
            pass
    return _ExecutorResult({
        "failed": True,
        "changed": False,
        "rc": rc,
        "msg": "ansiroll: could not parse module output",
        "module_stdout": out,
        "module_stderr": err,
    }, ("module_stdout", "module_stderr"))


def _normalize_module_result(result):
    if not isinstance(result, dict):
        return result
    if "stdout" in result and "stdout_lines" not in result:
        stdout = result.get("stdout")
        result["stdout_lines"] = stdout.splitlines() if isinstance(stdout, str) else []
    if "stderr" in result and "stderr_lines" not in result:
        stderr = result.get("stderr")
        result["stderr_lines"] = stderr.splitlines() if isinstance(stderr, str) else []
    return result


def _result_failed(res):
    # TaskResult.is_failed: an evaluated failed_when decides the outcome even
    # when the result says failed (e.g. until retries exhausted before 2.21).
    if not _core_at_least(2, 21) and "failed_when_result" in res:
        return bool(res["failed_when_result"])
    return bool(res.get("failed"))


def _status_of(res, *, failed=None):
    if failed is None:
        failed = _result_failed(res)
    if failed:
        return "failed"
    if res.get("unreachable"):
        return "unreachable"
    if res.get("skipped"):
        return "skipped"
    if res.get("changed"):
        return "changed"
    return "ok"


def _hostname():
    try:
        import socket
        return socket.gethostname()
    except Exception:
        return "localhost"


def _inventory_hostname_short(host):
    name = str(host)
    if _core_at_least(2, 13) and any(
            re.match(pattern, name, flags) for pattern, flags in _ANSIROLL_INVENTORY_ADDRESS_PATTERNS):
        return name
    return name.split(".", 1)[0]


def _state_json_default(value):
    # The final state can include lazy play vars which were never resolved.
    return None if _is_undef(value) else str(value)


def _standalone_inventory_alias(templater, alias, host, scope, extra_vars, play):
    ctx = {**scope, **(extra_vars or {}),
           "__ansiroll_controller_env": play.get("inventory_controller_env", {}),
           "__ansiroll_controller_config": {
               **(play.get("controller_config") or {}), **(play.get("inventory_controller_config") or {}),
           }}
    if play.get("playbook_dir"):
        ctx["playbook_dir"] = play["playbook_dir"]
    ctx.setdefault("omit", _OMIT)
    ctx.setdefault("hostvars", {host: dict(ctx)})
    ctx.setdefault("vars", _vars_snapshot(ctx))
    rendered = templater.render_string(alias, ctx)
    return rendered if isinstance(rendered, str) and rendered else host


def main(plays, modules, ansiballz_code, host_vars=None, check_mode=False, diff_mode=False,
         become_password=None, defer_handlers=False, initial_notified=None,
         extra_vars=None, pretty=False, profile=False, module_bundle=None,
         resource_reader=None, engine_bootstrap=None, native_only=False, launcher_host=None):
    runtime_started = time.monotonic()
    _initialize_time_locale()
    host_vars = dict(host_vars or {})
    configured_host = host_vars.get("inventory_hostname")
    if launcher_host is None and configured_host:
        # Direct Runtime API callers provide their inventory hostname as data.
        host_vars["inventory_hostname"] = configured_host = _mark_unsafe(configured_host)
    host = _decode_included_var(configured_host)
    pending_alias = host if _looks_templated(host) and not isinstance(host, _NO_TEMPLATE) else None
    if not isinstance(host, str) or not host or pending_alias is not None:
        host = launcher_host or _hostname()
    inventory_defaults = {
        "inventory_hostname_short": _mark_unsafe(_inventory_hostname_short(host)),
        "group_names": ["ungrouped"],
    }
    if not configured_host:
        inventory_defaults["inventory_hostname"] = _mark_unsafe(host)
    failed = False
    total = {"ok": 0, "changed": 0, "failures": 0, "skipped": 0,
             "unreachable": 0, "rescued": 0, "ignored": 0}
    profile_totals = {}
    task_profile_totals = {}
    task_wall_totals = {}
    engine_profile = {
        "bootstrap": float(engine_bootstrap or 0.0),
        "runtime_init": 0.0,
        "play_execution": 0.0,
        "worker_cleanup": 0.0,
        "workers_started": 0,
        "worker_identities": {},
        "worker_auth": 0.0,
        "worker_spawn": 0.0,
        "worker_bundle": 0.0,
        "worker_startup": 0.0,
    }
    rt = None
    vars_file_host_vars = {**inventory_defaults, **host_vars}
    # Keep inventory and host writes separate from each play's merged scope.
    host_state = dict(host_vars)
    host_var_overrides = {}
    delegated_ansible_facts_overrides = set()
    delegated_fact_writes = {}
    include_vars_layer = {}
    module_fact_layer = {}
    for play in plays:
        if failed:
            # A host that failed is removed from the rest of the playbook.
            break
        if pretty:
            banner = "PLAY [%s] " % (play.get("name") or play.get("hosts") or "")
            sys.stdout.write("\n" + banner + "*" * max(3, 79 - len(banner)) + "\n")
        init_started = time.monotonic()
        play_host_vars = {**host_state, **module_fact_layer, **include_vars_layer, **host_var_overrides}
        if isinstance(play_host_vars.get("ansible_facts"), dict):
            # The live namespace is updated in place to preserve lazy play bindings.
            play_host_vars["ansible_facts"] = play_host_vars["ansible_facts"].copy()
        rt = Runtime(modules, ansiballz_code, play_host_vars, check_mode=check_mode,
                     diff_mode=diff_mode,
                     become_password=become_password, extra_vars=extra_vars,
                     pretty=pretty, profile=profile, module_bundle=module_bundle,
                     resource_reader=resource_reader,
                     host_var_overrides=host_var_overrides,
                     native_only=native_only, inventory_defaults=inventory_defaults, inventory_host=host,
                     inventory_alias_play=play if pending_alias is not None else None,
                     standalone_delegated_facts=delegated_fact_writes,
                     delegated_ansible_facts_overrides=delegated_ansible_facts_overrides)
        if pending_alias is not None:
            pending_alias = None
            host = rt.host
            inventory_defaults = rt._inventory_defaults
            host_state.update({key: rt.vars[key] for key in ("inventory_hostname", "inventory_hostname_short")})
            vars_file_host_vars = {**inventory_defaults, **host_state}
        rt._include_vars_layer = dict(include_vars_layer)
        rt._module_fact_layer = dict(module_fact_layer)
        rt._standalone_host_state = host_state
        rt._vars_file_host_vars = vars_file_host_vars
        engine_profile["runtime_init"] += time.monotonic() - init_started
        try:
            play_started = time.monotonic()
            rt.run_play(play, defer_handlers=defer_handlers, initial_notified=initial_notified)
        except MissingHandler as ex:
            sys.stderr.write("ERROR: %s\n" % ex)
            return 1
        except VarsFilesError as ex:
            sys.stderr.write("[ERROR]: %s\n" % ex)
            return ex.rc
        finally:
            engine_profile["play_execution"] += time.monotonic() - play_started
            cleanup_started = time.monotonic()
            rt.cleanup()  # shut the worker down
            engine_profile["worker_cleanup"] += time.monotonic() - cleanup_started
        host_var_overrides = rt._set_fact_overrides
        include_vars_layer = rt._include_vars_layer
        module_fact_layer = rt._module_fact_layer
        delegated_fact_writes = rt._standalone_delegated_facts
        failed = failed or rt.failed
        for k in total:
            total[k] += rt.stats.get(k, 0)
        for module_name, values in rt.profile_totals.items():
            aggregate = profile_totals.setdefault(module_name, {
                "count": 0, "worker_load": 0.0, "worker_run": 0.0,
                "worker_total": 0.0, "worker_identities": {},
            })
            for key in ("count", "worker_load", "worker_run", "worker_total"):
                aggregate[key] += values.get(key, 0)
            for identity, count in values.get("worker_identities", {}).items():
                identities = aggregate["worker_identities"]
                identities[identity] = identities.get(identity, 0) + count
        for task_key, values in rt.task_profile_totals.items():
            aggregate = task_profile_totals.setdefault(task_key, {
                "name": values.get("name"),
                "action": values.get("action"),
                "count": 0,
                "total": 0.0,
                "module": 0.0,
                "engine": 0.0,
                "max": 0.0,
                "worker_identities": {},
            })
            for key in ("count", "total", "module", "engine"):
                aggregate[key] += values.get(key, 0)
            aggregate["max"] = max(aggregate["max"], values.get("max", 0))
            for identity, count in values.get("worker_identities", {}).items():
                identities = aggregate["worker_identities"]
                identities[identity] = identities.get(identity, 0) + count
        for task_key, values in rt.task_wall_totals.items():
            aggregate = task_wall_totals.setdefault(task_key, {
                "name": values.get("name"),
                "action": values.get("action"),
                "count": 0,
                "total": 0.0,
                "max": 0.0,
            })
            for key in ("count", "total"):
                aggregate[key] += values.get(key, 0)
            aggregate["max"] = max(aggregate["max"], values.get("max", 0))
        for key in ("workers_started", "worker_auth", "worker_spawn",
                    "worker_bundle", "worker_startup"):
            engine_profile[key] += rt.engine_profile.get(key, 0)
        for identity, count in rt.engine_profile.get("worker_identities", {}).items():
            identities = engine_profile["worker_identities"]
            identities[identity] = identities.get(identity, 0) + count
    if rt is not None:
        host = rt.host
    if not pretty:
        # Emit the accumulated var state + pending handler notifications so a controller
        # can carry them into the next segment (segment-driven delegation).
        state = {"vars": rt._state_vars() if rt else host_vars, "notified": rt.notified if rt else []}
        if _contains_typed_mapping_keys(state["vars"]):
            packed = _pack_include_value(state["vars"])
            state["vars"] = packed["value"]
            if "mapping_keys" in packed:
                state["mapping_keys"] = packed["mapping_keys"]
        sys.stdout.write("%s %s\n" % (STATE_MARKER, json.dumps(state, default=_state_json_default)))
        # Authoritative recap line for controllers (the strategy parses this).
        sys.stdout.write("%s %s\n" % (STATS_MARKER, json.dumps({"host": host, "stats": total})))
        sys.stdout.flush()
    s = total
    if pretty:
        sys.stdout.write("\nPLAY RECAP " + "*" * 68 + "\n")
        sys.stdout.write(
            "%-26s : ok=%-4d changed=%-4d unreachable=%-4d failed=%-4d "
            "skipped=%-4d rescued=%-4d ignored=%-4d\n"
            % (host, s["ok"] + s["changed"], s["changed"], s["unreachable"],
               s["failures"], s["skipped"], s["rescued"], s["ignored"]))
        sys.stdout.flush()
    else:
        sys.stderr.write(
            "\nPLAY RECAP [%s] : ok=%d changed=%d unreachable=%d failed=%d "
            "skipped=%d rescued=%d ignored=%d\n"
            % (host, s["ok"] + s["changed"], s["changed"], s["unreachable"],
               s["failures"], s["skipped"], s["rescued"], s["ignored"])
        )
    if profile:
        engine_profile["runtime_total"] = time.monotonic() - runtime_started
        engine_profile["total"] = (
            engine_profile["bootstrap"] + engine_profile["runtime_total"]
        )
        engine_profile["profiled_module_total"] = sum(
            values.get("worker_total", 0.0)
            for values in profile_totals.values()
        )
        engine_profile["runtime_outside_profiled_modules"] = max(
            0.0,
            engine_profile["runtime_total"]
            - engine_profile["profiled_module_total"],
        )
        engine_profile["worker_tasks"] = [
            {
                "name": values.get("name"),
                "action": values.get("action"),
                "worker_identities": values.get("worker_identities", {}),
            }
            for values in task_profile_totals.values()
            if values.get("worker_identities")
        ]
        task_rows = []
        for task_key, wall in task_wall_totals.items():
            execution = task_profile_totals.get(task_key) or {}
            module_total = float(execution.get("module") or 0.0)
            wall_total = float(wall.get("total") or 0.0)
            task_rows.append({
                "name": wall.get("name"),
                "action": wall.get("action"),
                "count": wall.get("count", 0),
                "total": wall_total,
                "module": module_total,
                "engine": max(0.0, wall_total - module_total),
                "max": wall.get("max", 0.0),
            })
        engine_profile["slow_tasks"] = sorted(
            task_rows,
            key=lambda value: value.get("total", 0.0),
            reverse=True,
        )[:15]
        engine_profile["slow_engine_tasks"] = sorted(
            task_rows,
            key=lambda value: value.get("engine", 0.0),
            reverse=True,
        )[:15]
        sys.stderr.write(
            "ANSIROLL_PROFILE_SUMMARY %s\n"
            % json.dumps(profile_totals, sort_keys=True)
        )
        sys.stderr.write(
            "ANSIROLL_ENGINE_PROFILE %s\n"
            % json.dumps(engine_profile, sort_keys=True)
        )
        sys.stderr.flush()
    return 1 if failed else 0


# ---------------------------------------------------------------------------
# Agent mode: a long-lived process driven by the controller over a bidirectional
# length-prefixed JSON channel (fd 0 in, a dup of fd 1 out). Results stream live,
# the module worker stays warm for the whole play, and delegated / controller-
# coupled tasks are handed back to the controller inline (no re-ships).
# ---------------------------------------------------------------------------

# Tiny bootstrap passed via `python3 -c`: read the agent source as the first frame,
# exec it, then hand control to agent_main() which drives the channel.
AGENT_BOOTSTRAP = (
    "import os,struct\n"
    "def _r(n):\n"
    " b=b''\n"
    " while len(b)<n:\n"
    "  c=os.read(0,n-len(b))\n"
    "  if not c: os._exit(0)\n"
    "  b+=c\n"
    " return b\n"
    "_n=struct.unpack('>I',_r(4))[0]\n"
    "_src=_r(_n).decode('utf-8','surrogateescape')\n"
    "_g={'__name__':'__ansiroll_agent__'}\n"
    "exec(compile(_src,'<ansiroll-agent>','exec'),_g)\n"
    "_g['agent_main']()\n"
)


def _chan_read_exact(n):
    buf = b""
    while len(buf) < n:
        c = os.read(0, n - len(buf))
        if not c:
            return None
        buf += c
    return buf


def _chan_recv():
    head = _chan_read_exact(4)
    if head is None:
        return None
    (n,) = struct.unpack(">I", head)
    body = _chan_read_exact(n)
    if body is None:
        return None
    return json.loads(body.decode("utf-8", "surrogateescape"))


def _chan_send(out_fd, obj):
    b = json.dumps(obj, default=str).encode("utf-8", "surrogateescape")
    view = memoryview(struct.pack(">I", len(b)) + b)
    while view:
        written = os.write(out_fd, view)
        if not written:
            raise OSError("agent channel write made no progress")
        view = view[written:]


def _delegate_template_value(value):
    if isinstance(value, _NO_TEMPLATE) and _looks_templated(value, comments=True):
        return {"__ansiroll_unsafe__": str(value)}
    if isinstance(value, (dict, _RawSnapshotMapping)):
        return {key: _delegate_template_value(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, _LazyMappingEntries, _RawSnapshotList)):
        return [_delegate_template_value(item) for item in value]
    return value


_SYNCHRONIZE_VARS = frozenset((
    "ansible_connection", "ansible_rsync_path", "ansible_port", "ansible_ssh_pass", "ansible_password",
    "ansible_user", "ansible_ssh_args", "ansible_ssh_common_args", "ansible_ssh_extra_args",
    "ansible_ssh_private_key_file", "ansible_private_key_file",
    "ansible_ssh_port", "ansible_ssh_user", "ansible_ssh_password",
    "ansible_ssh_timeout", "ansible_ssh_retries", "ansible_ssh_verbosity",
    "ansible_host_key_checking", "ansible_ssh_host_key_checking", "ansible_pipelining",
    "ansible_ssh_pipelining", "ansible_sftp_batch_mode", "ansible_ssh_use_tty",
    "ansible_podman_executable", "ansible_podman_extra_args",
    "ansible_docker_extra_args",
    "ansible_become", "ansible_become_method", "ansible_become_user", "ansible_become_password",
    "ansible_become_pass", "ansible_become_exe", "ansible_become_flags",
    "ansible_sudo_user", "ansible_sudo_exe", "ansible_sudo_flags", "ansible_sudo_pass", "ansible_sudo_chdir",
    "ansible_su_user", "ansible_su_exe", "ansible_su_flags", "ansible_su_pass", "ansible_su_prompt_l10n",
))


def _delegate_fallback_member(value, key, undefined, errors, mapping_keys, path, scalars, unsafe_paths, on_bad_key):
    try:
        return _delegate_fallback_value(value[key], undefined, errors, mapping_keys, path, scalars, unsafe_paths,
                                        on_bad_key)
    except (_CapturedTemplateError, _UnavailableControllerVaultError) as error:
        errors.append((path, str(error)))
    except jinja2.UndefinedError as error:
        if error.__cause__ is None:
            undefined.append(path)
        else:
            # Native Ansible chains a deferred template error to its cause.
            errors.append((path, str(error.__cause__)))
    except Exception as error:
        errors.append((path, "%s: %s" % (type(error).__name__, error)))
    return None


def _delegate_fallback_value(value, undefined, errors, mapping_keys, path=(), scalars=None, unsafe_paths=None,
                             on_bad_key=None):
    """Keep each member's position and classify failures at its own path."""
    if isinstance(value, _UnavailableControllerVault):
        errors.append((path, _CONTROLLER_VAULT_ERROR))
        return None
    if isinstance(value, (dict, _RawSnapshotMapping)):
        keys = list(value)
        native_text_type = scalars[2] if scalars is not None else None
        if all(isinstance(key, str) and not isinstance(key, _FactKeyTemplate)
               and (native_text_type is None or not isinstance(key, native_text_type)) for key in keys):
            wire_keys = keys
        else:
            # Index this mapping on the wire so 8080 and '8080' never collide.
            encoded_keys = []
            supported_keys = []
            for key in keys:
                try:
                    encoded = _wire_mapping_key(key, native_text_type, encode=on_bad_key is not None)
                except (TypeError, ValueError):
                    if on_bad_key is None:
                        raise
                    on_bad_key()
                    continue
                encoded_keys.append(encoded)
                supported_keys.append(key)
            keys = supported_keys
            wire_keys = [str(index) for index in range(len(keys))]
            if keys:
                mapping_keys.append((path, encoded_keys))
        return {wire_key: _delegate_fallback_member(value, key, undefined, errors, mapping_keys,
                                                    (*path, wire_key), scalars, unsafe_paths, on_bad_key)
                for wire_key, key in zip(wire_keys, keys)}
    if isinstance(value, (list, tuple, _LazyMappingEntries, _RawSnapshotList)):
        return [_delegate_fallback_member(value, index, undefined, errors, mapping_keys,
                                          (*path, index), scalars, unsafe_paths, on_bad_key)
                for index in range(len(value))]
    value = _fail_on_undef(value)
    if scalars is not None:
        paths, scalar_types, native_text_type = scalars
        if native_text_type is not None and isinstance(value, native_text_type):
            marker = _wire_mapping_key(value, native_text_type)
            paths.append((path, marker))
            return marker["native_text"][0]
        if isinstance(value, scalar_types):
            paths.append((path, _encode_delegated_key(value)))
            return None
    if unsafe_paths is not None and isinstance(value, _NO_TEMPLATE) and _looks_templated(value, comments=True):
        unsafe_paths.append(path)
    return value


class _LegacyDatetimeKey:
    """An exact datetime key that exceeds the legacy interpreter's range."""

    __slots__ = ("_timestamp",)

    def __init__(self, timestamp):
        self._timestamp = timestamp

    def isoformat(self):
        return self._timestamp

    def __hash__(self):
        return hash((_LegacyDatetimeKey, self._timestamp))

    def __eq__(self, other):
        if not isinstance(other, _LegacyDatetimeKey):
            return NotImplemented
        return self._timestamp == other._timestamp

    def __repr__(self):
        return "_LegacyDatetimeKey(%r)" % self._timestamp


def _encode_delegated_key(key):
    from datetime import date, datetime

    if isinstance(key, (datetime, _LegacyDatetimeKey)):
        return {"datetime": key.isoformat()}
    if isinstance(key, date):
        return {"date": key.isoformat()}
    if isinstance(key, bytes):
        return {"bytes": base64.b64encode(key).decode("ascii")}
    if isinstance(key, range):
        return {"range": [key.start, key.stop, key.step]}
    if isinstance(key, complex):
        return {"complex": [key.real, key.imag]}
    if key is Ellipsis:
        return {"ellipsis": True}
    raise TypeError("Unsupported delegated mapping key type %s" % type(key).__name__)


_WIRE_SCALAR_TYPES = (_dt.date, bytes, range, complex, type(Ellipsis))


def _wire_mapping_key(key, native_text_type, *, encode=False):
    if isinstance(key, tuple):
        return [_wire_mapping_key(part, native_text_type, encode=encode) for part in key]
    if isinstance(key, _FactKeyTemplate):
        return {"fact_template": str(key)}
    if native_text_type is not None and isinstance(key, native_text_type):
        unsafe = isinstance(key, _LegacyNativeUnsafeText) or getattr(key, "__UNSAFE__", False)
        return {"native_text": [str.__str__(key), unsafe]}
    if encode and key is not None and not isinstance(key, (str, int, float)):
        return _encode_delegated_key(key)
    return key


def _pack_delegated_value(value, *, preserve_scalars=False, preserve_unsafe=False, native_text_type=None,
                          on_bad_key=None):
    undefined, errors, mapping_keys = [], [], []
    scalar_types = _WIRE_SCALAR_TYPES if preserve_scalars else ()
    scalars = []
    unsafe_paths = [] if preserve_unsafe else None
    scalar_pack = (scalars, scalar_types, native_text_type) if preserve_scalars or native_text_type else None
    value = _delegate_fallback_value(value, undefined, errors, mapping_keys,
                                     scalars=scalar_pack, unsafe_paths=unsafe_paths, on_bad_key=on_bad_key)
    result = {"value": json.loads(json.dumps(value, default=str)), "undefined": undefined}
    if errors:
        result["errors"] = errors
    if mapping_keys:
        result["mapping_keys"] = json.loads(json.dumps(mapping_keys, default=_encode_delegated_key))
    if scalars:
        result["scalars"] = scalars
    if unsafe_paths:
        result["unsafe_paths"] = unsafe_paths
    return result


def _contains_typed_mapping_keys(value):
    pending = [value]
    seen = set()
    while pending:
        member = pending.pop()
        if isinstance(member, (dict, list, tuple)) and id(member) not in seen:
            seen.add(id(member))
            if isinstance(member, dict):
                if any(not isinstance(key, str) or isinstance(key, _FactKeyTemplate) for key in member):
                    return True
                pending.extend(member.values())
            else:
                pending.extend(member)
    return False


def _contains_wire_types(value, scalar_types):
    pending = [value]
    seen = set()
    while pending:
        member = pending.pop()
        if isinstance(member, scalar_types):
            return True
        if isinstance(member, (dict, list, tuple)) and id(member) not in seen:
            seen.add(id(member))
            if isinstance(member, dict):
                pending.extend(dict.keys(member))
                pending.extend(dict.values(member))
            elif isinstance(member, list):
                pending.extend(list.__iter__(member))
            else:
                pending.extend(member)
    return False


def _pack_include_value(value, *, preserve_scalars=False, preserve_unsafe=False, native_text_type=None,
                        on_unsupported=None):
    skipped_key = False

    def skip_key():
        nonlocal skipped_key
        skipped_key = True

    try:
        packed = _pack_delegated_value(value, preserve_scalars=preserve_scalars, preserve_unsafe=preserve_unsafe,
                                       native_text_type=native_text_type, on_bad_key=skip_key)
    except (TypeError, ValueError):
        skip_key()
        packed = {"value": json.loads(json.dumps(value, default=str, skipkeys=True)), "undefined": []}
    if skipped_key and on_unsupported is not None:
        on_unsupported("ansiroll: result contains unsupported mapping keys. Some entries may be omitted.")
    return packed


def _pack_loop_result(result, *, preserve_scalars=False, preserve_unsafe=False, native_text_type=None,
                      on_unsupported=None):
    """Encode the loop's generated allitems list once, with references by result index."""
    entries = result.get("results")
    shared = None
    indices = []
    if isinstance(entries, list):
        for i, entry in enumerate(entries):
            extended = getattr(entry, "extended", None)
            if extended and "allitems" in extended:
                items = extended["allitems"]
                if shared is None:
                    shared = items
                if items is shared:
                    indices.append(i)
    pack_options = {"preserve_scalars": preserve_scalars, "preserve_unsafe": preserve_unsafe,
                    "native_text_type": native_text_type, "on_unsupported": on_unsupported}
    if not indices:
        return _pack_include_value(result, **pack_options)
    compact = list(entries)
    for i in indices:
        entry = entries[i]
        compact[i] = {**entry, "ansible_loop": {
            key: value for key, value in entry.extended.items() if key != "allitems"
        }}
    packed = _pack_include_value({**result, "results": compact}, **pack_options)
    packed["loop_allitems"] = _pack_include_value(shared, **pack_options)
    packed["loop_allitems_indices"] = indices
    return packed


def _restore_loop_allitems(result, packed, restore):
    if "loop_allitems" in packed:
        shared = restore(packed["loop_allitems"])
        for i in packed["loop_allitems_indices"]:
            result["results"][i]["ansible_loop"]["allitems"] = shared
    return result


def _decode_delegated_key(key, *, mapping_key=True, fact_template=_FactKeyTemplate, native_text=_legacy_native_text):
    if isinstance(key, list):
        return tuple(_decode_delegated_key(part, fact_template=fact_template, native_text=native_text) for part in key)
    if isinstance(key, dict):
        if "fact_template" in key:
            return fact_template(key["fact_template"])
        if "bytes" in key:
            return base64.b64decode(key["bytes"], validate=True)
        if "date" in key:
            return _dt.date(*map(int, key["date"].split("-")))
        if "range" in key:
            return range(*key["range"])
        if "complex" in key:
            return complex(*key["complex"])
        if "ellipsis" in key:
            return Ellipsis
        if "native_text" in key:
            return native_text(*key["native_text"])
        return _decode_iso_datetime(key["datetime"], mapping_key=mapping_key)
    return key


def _decode_iso_datetime(timestamp, *, mapping_key=False):
    key_text = timestamp if mapping_key else None
    sub_minute = re.search(r"([+-])(\d\d):(\d\d):(\d\d)(?:\.(\d{6}))?$", timestamp)
    fromisoformat = getattr(_dt.datetime, "fromisoformat", None)
    if fromisoformat is not None and not sub_minute:
        return fromisoformat(timestamp)
    # Python 3.5 and 3.6 accept %z offsets without a colon.
    format_string = "%Y-%m-%dT%H:%M:%S"
    if sub_minute:
        timestamp = timestamp[:sub_minute.start()]
    elif re.search(r"[+-]\d\d:\d\d$", timestamp):
        timestamp = timestamp[:-3] + timestamp[-2:]
        format_string += "%z"
    if "." in timestamp:
        format_string = format_string.replace("%S", "%S.%f")
    value = fromisoformat(timestamp) if fromisoformat is not None else _dt.datetime.strptime(timestamp, format_string)
    if sub_minute:
        sign, hours, minutes, seconds, micros = sub_minute.groups()
        offset = _dt.timedelta(hours=int(hours), minutes=int(minutes), seconds=int(seconds),
                               microseconds=int(micros or 0))
        if sign == "-":
            offset = -offset
        if fromisoformat is not None:
            # fromisoformat can discard offsets smaller than one second.
            return value.replace(tzinfo=_dt.timezone(offset))
        # Older interpreters require offsets aligned to a whole minute.
        return _legacy_offset_datetime(value, offset, key_text)
    return value


def _legacy_offset_datetime(value, offset, key_text):
    try:
        return (value - offset).replace(tzinfo=_dt.timezone.utc)
    except OverflowError:
        # Round away from zero so the local time moves back into range.
        minute = _dt.timedelta(minutes=1)
        aligned = min(abs(offset) // minute + 1, 1439) * minute
        if offset.days < 0:
            aligned = -aligned
        adjustment = aligned - offset
        try:
            value += adjustment
        except OverflowError:
            if key_text is not None:
                # Clamping a key could overwrite a distinct entry.
                return _LegacyDatetimeKey(key_text)
            # Offsets of 24 hours are invalid. Use the closest instant the
            # legacy interpreter can represent when even 23:59 is too small.
            value = _dt.datetime.min if adjustment.days < 0 else _dt.datetime.max
        return value.replace(tzinfo=_dt.timezone(aligned))


def _replace_delegated_values(value, replacements):
    for path, replacement in replacements:
        if not path:
            return replacement
        container = value
        for key in path[:-1]:
            container = container[key]
        container[path[-1]] = replacement
    return value


def _restore_wire_scalars(value, scalars, *, native_text=_legacy_native_text):
    return _replace_delegated_values(
        value, ((path, _decode_delegated_key(scalar, mapping_key=False, native_text=native_text))
                for path, scalar in scalars))


def _restore_rescue_scalars(packed):
    return _restore_wire_scalars(packed["value"], packed.get("scalars", ()))


def _restore_agent_rescue_value(packed):
    restored = _restore_rescue_scalars(packed)
    missing = _AnsirollUndefined(hint="Undefined element in rescued task state")
    replacements = [(path, missing) for path in packed.get("undefined", ())]
    replacements.extend((path, _captured(message)) for path, message in packed.get("errors", ()))
    restored = _replace_delegated_values(restored, replacements)
    _restore_delegated_mapping_keys(restored, packed.get("mapping_keys", ()))
    return _mark_unsafe(restored)


def _restore_startup_loop_items(wire, snapshots):
    if wire is None:
        return
    table, references = wire
    values = []
    for private, packed in table:
        if private:
            items = _restore_agent_rescue_value(packed)
        else:
            items = _restore_rescue_scalars(packed)
            _restore_delegated_mapping_keys(items, packed.get("mapping_keys", ()))
        values.append(items)
    for scope, entries in references.items():
        snapshot = snapshots[scope]
        for name, index, slot in entries:
            if name in snapshot:
                snapshot[name]["results"][index]["ansible_loop"]["allitems"] = values[slot]


def _restore_delegated_mapping_keys(value, mapping_keys, *, fact_template=_FactKeyTemplate,
                                    native_text=_legacy_native_text):
    # Decode inner mappings before changing the keys used to reach them.
    for path, keys in reversed(mapping_keys):
        container = value
        for key in path:
            container = container[key]
        entries = {_decode_delegated_key(key, fact_template=fact_template, native_text=native_text): container[str(index)]
                   for index, key in enumerate(keys)}
        container.clear()
        container.update(entries)
    return value


def _public_loop_payload(value):
    packed = _pack_include_value(value)
    # Walk the same paths as the typed codec, but use JSON-safe keys for
    # display. Preserve existing text keys even when a typed key spells one.
    for path, keys in reversed(packed.get("mapping_keys", ())):
        container = packed["value"]
        for key in path:
            container = container[key]
        decoded = [_decode_delegated_key(key) for key in keys]
        text_keys = {str(key) for key in decoded if isinstance(key, str)}
        display = {}
        for i, key in enumerate(decoded):
            name = str(key)
            if not isinstance(key, str):
                suffix = 1
                while name in text_keys or name in display:
                    name = "%s (%d)" % (key, suffix)
                    suffix += 1
            display[name] = container[str(i)]
        container.clear()
        container.update(display)
    return packed["value"]


def _resolve_delegated_play_var(name, scope, templater, *, members=None, member=None,
                                preserve_scalars=False, native_text_type=None):
    """Materialize an agent-only alias after the controller asks for it."""
    previous = templater._resolving_delegated_file_value
    templater._resolving_delegated_file_value = members is not None and _core_at_least(2, 19)
    try:
        if member is not None:
            container, key = members[member]
            rendered = container[key]
        else:
            rendered = scope[name]
            if name == "hostvars" or not isinstance(scope, _PlayVarScope) or isinstance(rendered, _TaskVarTemplate):
                rendered = templater.resolve_variable(name, rendered, scope)
        mapping = isinstance(rendered, (dict, _RawSnapshotMapping))
        if members is not None and (mapping or isinstance(rendered, (list, tuple, _LazyMappingEntries, _RawSnapshotList))):
            # Send the container's shape without reading any of its members.
            def reserve(key):
                index = len(members)
                members.append((rendered, key))
                return index

            slots = ({key: reserve(key) for key in rendered} if mapping
                     else [reserve(index) for index in range(len(rendered))])
        else:
            slots = None
        if members is not None and _core_at_least(2, 19) and isinstance(rendered, _Omit):
            return {"value": None, "undefined": [], "omit_paths": [[]]}
        result = _pack_delegated_value(rendered if slots is None else slots,
                                       preserve_scalars=preserve_scalars, native_text_type=native_text_type)
        if slots is not None:
            result["lazy_members"] = True
            if isinstance(rendered, _HostVarView):
                result["hostvar_view"] = True
        return result
    except _CapturedTemplateError as error:
        return {"error": str(error)}
    except jinja2.UndefinedError as error:
        result = {"value": None, "undefined": [[]]}
        if members is not None and _core_at_least(2, 19):
            result["undefined_hint"] = str(error)
        return result
    except Exception as error:
        # Finish the channel exchange even when a plugin or expression fails.
        return {"error": "%s: %s" % (type(error).__name__, error)}
    finally:
        templater._resolving_delegated_file_value = previous


def _is_inline_template_data(value):
    """Check raw data without resolving any members or losing types on the wire."""
    pending = [value]
    seen = set()
    while pending:
        member = pending.pop()
        kind = type(member)
        if kind in (dict, list):
            if id(member) in seen:
                continue
            seen.add(id(member))
            if kind is dict:
                if any(type(key) is not str or _looks_templated(key) for key in member):
                    return False
                if len(member) == 1 and ("__ansiroll_unsafe__" in member or "__ansiroll_vault__" in member):
                    return False
                pending.extend(member.values())
            else:
                pending.extend(member)
        elif kind is str:
            if _looks_templated(member):
                return False
        elif kind not in (int, float, bool, type(None)):
            return False
    return True


def _delegate_vars(ctx, templater=None, resolve_keys=None, deferred=None, *,
                   lazy_play=None, controller_vars=None, inline_literals=False, metadata=None, template_metadata=None,
                   template_native_text=False):
    """Return the serializable part of a task context for controller actions."""
    safe = {}
    scope = templater._play_var_scope(ctx, strict=False) if templater is not None else ctx
    for key, value in (ctx or {}).items():
        if key in ("vars", _DEFER_LOOKUP_NAMES, _TEMPLATE_FILE_TEXT):
            continue
        if metadata is not None and key == "hostvars":
            continue  # The native executor retains the inventory's host scope.
        if key == "omit" and deferred is not None and key not in resolve_keys:
            continue
        try:
            if deferred is not None and key not in resolve_keys:
                if isinstance(value, _TaskVarTemplate):
                    deferred[key] = "task"
                elif isinstance(value, _PlayVarTemplate):
                    deferred[key] = "play"
                elif isinstance(value, (_LazyTplDict, _LazyTplList)) and value._dynamic:
                    if not (inline_literals and _is_inline_template_data(value._raw)):
                        deferred[key] = "task" if value._task_vars else "play"
                    value = value._raw
                elif isinstance(value, _RegisteredResult) or (
                        isinstance(value, _NO_TEMPLATE) and _looks_templated(value, comments=True)):
                    deferred[key] = "data"
                elif metadata is not None and value == _delegate_template_value(value):
                    # The controller can reuse an identical authored value, provided
                    # serialization is not erasing runtime template-data markers.
                    deferred[key] = "original"
                if (lazy_play is not None and deferred.get(key) == "play"
                        and (controller_vars or {}).get(key) != value):
                    lazy_play.add(key)
            eager_snapshot = False
            if templater is not None and (resolve_keys is None or key in resolve_keys):
                if isinstance(value, _PlayVarTemplate):
                    value = scope[key]
                    eager_snapshot = resolve_keys is None
                elif isinstance(value, _TaskVarTemplate) or (
                        isinstance(value, (_LazyTplDict, _LazyTplList)) and value._dynamic):
                    value = templater.resolve_variable(key, value, scope)
                    eager_snapshot = resolve_keys is None
            unavailable_vault = template_metadata is not None and _contains_wire_types(
                value, (_UnavailableControllerVault,))
            if eager_snapshot and not unavailable_vault:
                value = _delegate_template_value(value)
            # Materialize lazy values once so sending the frame cannot
            # resolve the same context a second time.
            if metadata is not None:
                packed = _pack_delegated_value(value, preserve_scalars=True)
                safe[key] = packed.pop("value")
                if any(packed.values()):
                    metadata[key] = packed
            elif template_metadata is not None and (
                    unavailable_vault or (template_native_text and (
                        _contains_typed_mapping_keys(value)
                        or _contains_wire_types(value, (_LegacyNativeText,) + _WIRE_SCALAR_TYPES)))):
                packed = _pack_delegated_value(
                    value, preserve_scalars=template_native_text,
                    native_text_type=_LegacyNativeText if template_native_text else None,
                    preserve_unsafe=unavailable_vault and eager_snapshot)
                safe[key] = packed.pop("value")
                template_metadata[key] = packed
            else:
                safe[key] = json.loads(json.dumps(value, default=str))
        except _UnavailableControllerVaultError as error:
            if template_metadata is None:
                raise
            safe[key] = None
            template_metadata[key] = {"undefined": [], "errors": [((), str(error))]}
        except (TypeError, ValueError, RecursionError, jinja2.UndefinedError):
            continue
    return safe


def _decode_controller_vars_file_values(variables):
    seen = set()

    def decode(value):
        if isinstance(value, dict) and value.keys() == {"__ansiroll_vault__"}:
            return _UnavailableControllerVault()
        if isinstance(value, (dict, list)) and id(value) not in seen:
            seen.add(id(value))
            members = value.items() if isinstance(value, dict) else enumerate(value)
            for key, member in members:
                value[key] = decode(member)
        return value

    for key, value in variables.items():
        variables[key] = decode(value)
    return variables


def agent_main():
    """Entry point when launched as a controller-driven agent (see AGENT_BOOTSTRAP).

    Reads PLAYS / MODULES / ANSIBALLZ_CODE / _INJECTED_* from the module globals
    (baked into the shipped source), runs the play streaming results, and services
    delegated tasks by asking the controller."""
    g = globals()
    _initialize_time_locale(g.get("_INJECTED_TIME_LOCALE", ""))
    plays = g["PLAYS"]
    modules = g["MODULES"]
    ansiballz = g["ANSIBALLZ_CODE"]
    host = g.get("_INJECTED_HOST") or _hostname()
    host_vars = {"inventory_hostname": host}
    host_vars.update(g.get("_BAKED_GROUP_VARS") or {})
    injected_vars = g.get("_INJECTED_VARS") or {}
    host_var_overrides = g.get("_INJECTED_HOST_VAR_OVERRIDES") or {}
    extra_vars = dict(g.get("_INJECTED_EXTRA_VARS") or {})
    mapping_keys = g.get("_INJECTED_VAR_MAPPING_KEYS") or {}
    var_scalars = g.get("_INJECTED_VAR_SCALARS")
    if var_scalars:
        _restore_wire_scalars(injected_vars, var_scalars.get("host", ()))
        _restore_wire_scalars(host_var_overrides, var_scalars.get("overrides", ()))
        _restore_wire_scalars(extra_vars, var_scalars.get("extra", ()))
    _restore_delegated_mapping_keys(injected_vars, mapping_keys.get("host", ()))
    _restore_delegated_mapping_keys(host_var_overrides, mapping_keys.get("overrides", ()))
    rescue = g.get("_INJECTED_RESCUE_FACTS")
    rescue_vars = _restore_agent_rescue_value(rescue) if rescue else {}
    _restore_startup_loop_items(g.get("_INJECTED_LOOP_ITEMS"), {
        "host": injected_vars, "overrides": host_var_overrides, "rescue": rescue_vars,
    })
    for variables in (injected_vars, extra_vars, host_var_overrides):
        _decode_controller_vars_file_values(variables)
    host_vars.update(injected_vars)
    host_var_overrides.update(rescue_vars)
    _restore_delegated_mapping_keys(extra_vars, mapping_keys.get("extra", ()))
    specialized_vars = dict(g.get("_SPECIALIZED_VARS") or {})
    specialized_vars.update(g.get("_FROZEN_VARS") or {})
    conflicts = sorted(k for k, value in specialized_vars.items()
                       if k in extra_vars and extra_vars[k] != value)
    if conflicts:
        raise RuntimeError(
            "runtime extra vars conflict with fixed build-time values: %s"
            % ", ".join(conflicts)
        )
    extra_vars.update(specialized_vars)
    become_pass = g.get("_INJECTED_BECOME_PASS")
    delegate_on_target = bool(g.get("_INJECTED_DELEGATE_ON_TARGET", False))
    skip_run_once = bool(g.get("_INJECTED_SKIP_RUN_ONCE", False))
    check_mode = bool(g.get("_INJECTED_CHECK_MODE", False))
    diff_mode = bool(g.get("_INJECTED_DIFF_MODE", False))
    os.environ["ANSIROLL_ACCELERATED_MODULES"] = str(
        g.get("_INJECTED_ACCELERATED_MODULES", "")
    )
    if g.get("_INJECTED_FAST_FACTS", False):
        os.environ["ANSIROLL_FAST_FACTS"] = "1"
    else:
        os.environ.pop("ANSIROLL_FAST_FACTS", None)

    # Reserve fd 1 for the channel; send stray stdout to stderr so it can't corrupt it.
    resp_fd = os.dup(1)
    try:
        os.dup2(2, 1)
    except OSError:
        pass
    sys.stdout = sys.stderr

    profile = bool(g.get("_INJECTED_PROFILE", False))
    native_only = bool(g.get("_INJECTED_NATIVE_ONLY", False))
    rt = Runtime(modules, ansiballz, host_vars, check_mode=check_mode,
                 diff_mode=diff_mode,
                 become_password=become_pass,
                 profile=profile, extra_vars=extra_vars,
                 host_var_overrides=host_var_overrides,
                 native_only=native_only,
                 skip_run_once=skip_run_once,
                 module_bundle=g.get("_ansiroll_import_bytes"),
                 resource_reader=g.get("_ansiroll_resource_read"))
    rt._invocation_check_mode = bool(g.get("_INJECTED_INVOCATION_CHECK_MODE", check_mode))
    rt.on_result = lambda frame: _chan_send(resp_fd, {"t": "result", "frame": frame})
    rt._controller_result_transport = True
    rt.on_task_start = lambda frame: _chan_send(resp_fd, {"t": "task_start", "frame": frame})
    rt.on_rescue = lambda task, result, args: _chan_send(resp_fd, {
        "t": "rescue",
        "task": task.get("runtime_id") or task.get("uuid"),
        "name": task.get("name"),
        "result": _pack_loop_result(result, preserve_scalars=True, native_text_type=_LegacyNativeText),
        "args": (_pack_include_value(args, preserve_scalars=True, native_text_type=_LegacyNativeText)
                 if args is not None else None),
    })
    rt.on_rescue_overrides = lambda writes: _chan_send(resp_fd, {
        "t": "rescue_overrides",
        "writes": [(_pack_include_value(facts, preserve_scalars=True, native_text_type=_LegacyNativeText), no_log, cacheable)
                   for facts, no_log, cacheable in writes],
    })
    rt.on_warning = lambda message: _chan_send(resp_fd, {"t": "warning", "message": message})

    def _gather_setup():
        _chan_send(resp_fd, {"t": "gather_setup"})
        reply = _chan_recv()
        if not reply or reply.get("t") != "gather_setup_result":
            raise RuntimeError("controller did not return setup options")
        return reply["setup"]

    rt.gather_setup_fn = _gather_setup
    rt.delegate_on_target = delegate_on_target

    def _delegate(task, args, become, ctx):
        # Only the agent has the play's bundled filters and lookup plugins.
        # Synchronize also reads connection and executable vars directly.
        action = (task.get("action") or "").rsplit(".", 1)[-1]
        template_native_text = (action == "template" and _legacy_templating()
                                and (ctx.get("__ansiroll_controller_config") or {}).get("DEFAULT_JINJA2_NATIVE") is True)
        missing_archive = bool(task.get("_missing_literal_unarchive_source"))
        if missing_archive:
            rt._executed_task_args = None
        native_action = action == "synchronize" or missing_archive
        modern_template = action == "template" and _core_at_least(2, 19)
        if action == "template":
            ctx = {**ctx, _TEMPLATE_FILE_TEXT: True}
        templater = rt.templater if action == "template" or native_action else None
        resolve_keys = None
        if native_action:
            resolve_keys = _SYNCHRONIZE_VARS if action == "synchronize" else set()
        block_template = action == "template" and any(_is_deferred_block_var(value) for value in ctx.values())
        # Modern rendering can read one member without resolving its siblings.
        defer_template = action == "template" and (
            modern_template or ctx.get(_DEFER_LOOKUP_NAMES) or block_template
        )
        if defer_template:
            resolve_keys = {"omit"}
        deferred = {} if resolve_keys is not None else None
        lazy_play = set() if native_action else None
        scope = templater._play_var_scope(ctx, strict=False) if templater is not None else ctx
        var_metadata = {} if missing_archive else None
        template_metadata = {} if action == "template" else None
        frame = {
            "t": "delegate", "uuid": task.get("uuid"),
            "runtime_id": task.get("runtime_id"),
            "action": task.get("action"), "args": args,
            "vars": _delegate_vars(scope, templater, resolve_keys, deferred,
                                   controller_vars=g.get("_INJECTED_VARS"), lazy_play=lazy_play,
                                   inline_literals=modern_template, metadata=var_metadata,
                                   template_metadata=template_metadata, template_native_text=template_native_text),
            "become": become, "to": task.get("delegate_to"),
            "become_user": rt.become_user,
            "check_mode": bool(rt.check_mode),
            "diff_mode": bool(rt.diff_mode),
            "no_log": bool(task.get("no_log")),
            "fallback": bool(task.get("fallback")),
            "search_dirs": task.get("search_dirs"),
            "name": task.get("name"),
        }
        if missing_archive:
            frame["var_metadata"] = var_metadata
            host_metadata = {}
            frame["host_updates"] = _delegate_vars(rt._set_fact_overrides, metadata=host_metadata)
            frame["host_metadata"] = host_metadata
        if template_metadata:
            frame["template_metadata"] = template_metadata
        if action == "template":
            if rt._copy_transfer_check_mode is not None:
                frame["copy_transfer_check_mode"] = rt._copy_transfer_check_mode
            if rt._copy_content_diff_mode is not None:
                frame["copy_content_diff_mode"] = rt._copy_content_diff_mode
        if task.get("become_omitted"):
            frame["become_omitted"] = True
        if lazy_play is not None and deferred:
            frame["deferred_vars"] = deferred
        if lazy_play:
            frame["lazy_play_vars"] = sorted(lazy_play)
        requested_names = lazy_play or set()
        members = [] if defer_template else None
        if defer_template:
            requested_names = {name for name, kind in deferred.items() if kind in ("task", "play")}
            if _legacy_non_native(ctx) and not ctx.get(_DEFER_LOOKUP_NAMES):
                # Legacy scalar block aliases were sent as template source.
                # Let the controller evaluate that source when the file uses it.
                requested_names.difference_update(
                    name for name, value in ctx.items() if isinstance(value, _BlockVarTemplate)
                )
            current = ctx.get("hostvars", {}).get(rt.host)
            if isinstance(current, _TaskHostVars):
                requested_names.add("hostvars")
                if modern_template and "hostvars" in frame["vars"]:
                    inline = [name for name, binding in current.task_bindings.items()
                              if ctx.get(name) is binding and name not in deferred
                              and isinstance(frame["vars"].get(name), (dict, list))]
                    if inline:
                        frame["inline_hostvars"] = {
                            "host": rt.host,
                            "keys": [key for key in current.key_order
                                     if key in current or key in current.task_bindings],
                            "inline": inline,
                        }
            frame["lazy_template_vars"] = sorted(requested_names)
            if _legacy_templating():
                frame["legacy_block_sources"] = sorted(
                    name for name in requested_names if isinstance(ctx.get(name), _BlockVarTemplate)
                )
            # Existing block aliases can perform lookups when Jinja binds names.
            frame["defer_template_names"] = bool(ctx.get(_DEFER_LOOKUP_NAMES) or (
                modern_template and not block_template
            ))
        _chan_send(resp_fd, frame)
        native_text_type = _LegacyNativeText if template_native_text else None
        reply = _chan_recv()
        while reply and reply.get("t") == "delegate_play_var":
            name = reply.get("name")
            member = reply.get("member")
            fallback = None
            if member is None and isinstance(name, str) and name in requested_names:
                template_vars = reply.get("template_vars") if defer_template else None
                if template_vars:
                    for key in ("template_mtime", "template_run_date"):
                        if template_vars.get(key) is not None:
                            template_vars[key] = _decode_iso_datetime(template_vars[key])
                    scope = templater._play_var_scope({**ctx, **template_vars}, strict=False)
                fallback = _resolve_delegated_play_var(name, scope, templater, members=members,
                                                       preserve_scalars=missing_archive or template_native_text,
                                                       native_text_type=native_text_type)
            elif members is not None and type(member) is int and 0 <= member < len(members):
                fallback = _resolve_delegated_play_var(None, scope, templater, members=members, member=member,
                                                       preserve_scalars=template_native_text,
                                                       native_text_type=native_text_type)
            _chan_send(resp_fd, {"t": "delegate_play_var_result", "fallback": fallback})
            reply = _chan_recv()
        if not reply or reply.get("t") != "delegate_result":
            return {"failed": True, "changed": False,
                    "msg": "ansiroll: controller did not return a delegate result"}
        if missing_archive and reply.get("executed_args") is not None:
            rt._executed_task_args = _restore_agent_rescue_value(reply["executed_args"])
        result = reply.get("result", {})
        diagnostics = reply.get("callback_diagnostics")
        return _ExecutorResult(result, callback_diagnostics=diagnostics) if diagnostics else result

    rt.unarchive_fallback_fn = _delegate
    if not delegate_on_target:
        rt.delegate_fn = _delegate

        def _controller_source(path, lookup_task_id=None, *, archive_decrypt=None):
            frame = {"t": "source", "path": path, "lookup_task_id": lookup_task_id}
            if archive_decrypt is not None:
                frame["archive_decrypt"] = archive_decrypt
            _chan_send(resp_fd, frame)
            reply = _chan_recv()
            if not reply or reply.get("t") != "source_result":
                raise RuntimeError("controller did not return a source result")
            source = reply.get("source") or {}
            if source.get("error"):
                raise RuntimeError(source["error"])
            try:
                data = base64.b64decode(source.get("data") or "")
            except Exception as ex:
                raise RuntimeError("invalid controller source data: %s" % ex)
            return {"data": data, "meta": source.get("meta") or {}}
        rt.controller_source_fn = _controller_source

    def _controller_vars_files():
        _chan_send(resp_fd, {"t": "vars_files"})
        reply = _chan_recv()
        if not reply or reply.get("t") != "vars_files_result":
            raise VarsFilesError("controller did not return vars_files")
        result = reply["result"]
        if result.get("error"):
            raise VarsFilesError(result["error"])
        variables = json.loads(result["vars"])
        _restore_delegated_mapping_keys(variables, result["mapping_keys"])
        result["vars"] = _decode_controller_vars_file_values(variables)
        return result

    rt.controller_vars_files_fn = _controller_vars_files
    failed = False
    total = {"ok": 0, "changed": 0, "failures": 0, "skipped": 0,
             "unreachable": 0, "rescued": 0, "ignored": 0}
    try:
        for play in plays:
            if not g.get("_INJECTED_GATHER_FACTS", True):
                play = dict(play, gather_facts=False)
            controller_lookups = g.get("_INJECTED_CONTROLLER_LOOKUPS")
            if controller_lookups:
                play = {**play, **{
                    key: {**(play.get(key) or {}), **values}
                    for key, values in controller_lookups.items()
                }}
            rt.run_play(play)
            failed = failed or rt.failed
            for k in total:
                total[k] += rt.stats.get(k, 0)
            rt.stats = {k: 0 for k in total}
            if failed:
                # A host that failed is removed from the rest of the playbook.
                break
    except (MissingHandler, VarsFilesError) as ex:
        _chan_send(resp_fd, {"t": "error", "message": str(ex)})
        return
    finally:
        rt.cleanup()
    _chan_send(resp_fd, {"t": "stats", "host": rt.host, "stats": total})
    _chan_send(resp_fd, {"t": "done", "failed": failed, "unreachable": rt.unreachable})
