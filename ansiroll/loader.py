"""
Parse an Ansible playbook into Ansiroll's data model.

We reuse ansible-core's own parser (static imports/roles are already inlined by the
time we see the objects), then lower each Play/Block/Task into plain dicts that the
inlined runtime can interpret. This module runs only at compile time.
"""

from __future__ import annotations

import errno
import os
import pkgutil
import re
import stat
import time
from bisect import bisect_left, bisect_right
from collections import deque
from copy import copy
from contextlib import contextmanager
from functools import lru_cache, partial
from itertools import accumulate, chain, product

from .compat import find_module, init_loader
from .accelerated_modules import NAMES as ACCELERATED_ACTIONS
from .accelerated_modules import can_accelerate

# Actions that are coupled to the controller and cannot run inside the single file.
CONTROLLER_COUPLED = {
    "fetch", "ansible.builtin.fetch",
    "add_host", "ansible.builtin.add_host",
    "group_by", "ansible.builtin.group_by",
    "include_tasks", "ansible.builtin.include_tasks",
    "include_role", "ansible.builtin.include_role",
    "include_vars", "ansible.builtin.include_vars",
    "reboot", "ansible.builtin.reboot",
    "synchronize", "ansible.posix.synchronize",
    "wait_for_connection", "ansible.builtin.wait_for_connection",
}

# Action plugins backed by controller-side files; handled by baking src at compile time.
BAKED_ACTIONS = {
    "template", "ansible.builtin.template",
    "copy", "ansible.builtin.copy",
    "unarchive", "ansible.builtin.unarchive",
}

# Official modules the copy/template action plugins execute on the target.
COPY_ACTION_MODULES = ("ansible.builtin.copy", "ansible.builtin.file")

_ITEM_RE = re.compile(r"{{\s*item\s*}}")
_JINJA_RE = re.compile(r"{{.*?}}")
# A src like "{{ playbook_dir }}/roles/{{ role }}/..." can match many files; past this it is left unbaked.
_ABSOLUTE_TREE_LIMIT = 4 * 1024 * 1024
_PLAYBOOK_DIR_RE = re.compile(r"{{\s*playbook_dir\s*}}")
_ROLE_PATH_RE = re.compile(r"{{\s*role_path\s*}}")
_ROLE_DIRECTORY_SEARCH_FLAG = getattr(os, "O_PATH", getattr(os, "O_SEARCH", None))
_USES_PLAYBOOK_DIR_RE = re.compile(r"({{|{%)((?!}}|%}).)*(?<![.\w])playbook_dir\b", re.S)
_CONTROLLER_LOOKUP_TERMS = {
    "env": re.compile(r"[A-Za-z_][A-Za-z0-9_]*"),
    "config": re.compile(r"[A-Z][A-Z0-9_]*"),
}
_LEGACY_FIRST_LOOKUP = re.compile(
    r"""lookup\s*\(\s*["'](?:ansible\.builtin\.)?(env|config)["']\s*,\s*["']([A-Za-z_][A-Za-z0-9_]*)["']"""
)
_LOOKUP_CALL_TEXT = re.compile(r"(?:lookup|query|q)\s*(?:\)\s*)*\(")


def _vault_secrets(vault_password_file=None):
    """Vault secrets from an explicit file, $ANSIBLE_VAULT_PASSWORD_FILE, or
    ansible.cfg's vault_password_file. Empty list when none is configured."""
    paths = [vault_password_file or os.environ.get("ANSIBLE_VAULT_PASSWORD_FILE")]
    if not paths[0]:
        try:
            from ansible import constants as C
            paths = [C.DEFAULT_VAULT_PASSWORD_FILE]
        except Exception:
            paths = []
    from ansible.parsing.vault import VaultSecret
    secrets = []
    for p in paths:
        if not p:
            continue
        try:
            with open(os.path.expanduser(p), "rb") as fh:
                secrets.append(("default", VaultSecret(fh.read().strip())))
        except OSError:
            pass
    return secrets


def load_adjacent_group_vars(playbook_path, vault_password_file=None):
    """Merge the playbook-adjacent group_vars that ansible-playbook would apply
    with an ad-hoc inventory (only the implicit `all` group exists there)."""
    init_loader()
    from ansible.parsing.dataloader import DataLoader

    loader = DataLoader()
    secrets = _vault_secrets(vault_password_file)
    if secrets:
        loader.set_vault_secrets(secrets)
    base = os.path.join(os.path.dirname(os.path.abspath(playbook_path)), "group_vars")
    files = []
    for ext in ("", ".yml", ".yaml", ".json"):
        candidate = os.path.join(base, "all" + ext)
        if os.path.isdir(candidate):
            files.extend(sorted(
                os.path.join(candidate, name) for name in os.listdir(candidate)
                if not name.startswith(".")
                and os.path.isfile(os.path.join(candidate, name))))
        elif os.path.isfile(candidate):
            files.append(candidate)
    merged = {}
    for path in files:
        try:
            data = loader.load_from_file(path, trusted_as_template=True)
        except TypeError:  # older ansible-core without the trust kwarg
            data = loader.load_from_file(path)
        merged.update(data or {})
    return _tag_untrusted(merged)


def parse_playbook(path, vault_password_file=None, *, extra_vars=None, on_playbook_open=None):
    """Return (plays, actions) where actions is the set of module names to embed."""
    init_loader()
    from ansible.parsing.dataloader import DataLoader
    from ansible.inventory.manager import InventoryManager
    from ansible.utils.vars import combine_vars
    from ansible.vars.manager import VariableManager
    from ansible.playbook import Playbook

    loader = _make_rewriting_loader(DataLoader)
    secrets = _vault_secrets(vault_password_file)
    if secrets:
        loader.set_vault_secrets(secrets)
    inventory = InventoryManager(loader=loader, sources=[])
    vm = VariableManager(loader=loader, inventory=inventory)
    if extra_vars:
        # Ansible can share its cached CLI extra vars across variable managers.
        vm._extra_vars = combine_vars(vm.extra_vars, extra_vars)
    loader.on_playbook_open = on_playbook_open
    pb = Playbook.load(path, variable_manager=vm, loader=loader)

    pb_dir = os.path.abspath(getattr(pb, "_basedir", None)
                             or os.path.dirname(os.path.abspath(path)))
    plays = []
    actions = set()
    uuids = {}
    runtime_writes = set()
    for play in pb.get_plays():
        loader.restore_legacy_import_fields(play)
        # Like ansible-playbook (cli/playbook.py, executor/playbook_executor.py):
        # run each play with the loader's basedir set to the directory of the
        # playbook file that defined it, so role, include and src lookups are
        # independent of the compiler's working directory.
        basedir = os.path.abspath(getattr(play, "_included_path", None) or pb_dir)
        loader.set_basedir(basedir)
        node = _convert_play(play, actions, basedir, runtime_writes=runtime_writes)
        compiled_play_vars = node.pop("_gather_compile_vars", None)
        hash_scope = node.pop("_gather_hash_scope", None)
        if compiled_play_vars is not None:
            node.update(_compile_gather_timeout(play, vm, loader, compiled_play_vars, hash_scope,
                                                replay_files=bool(node.get("ordered_vars_files"))))
        scoped_options = node.pop("_gather_setup_scoped", None)
        setup_compile_vars = node.pop("_gather_setup_compile_vars", None)
        if node.get("ordered_vars_files") or scoped_options:
            setup_layers = _gather_timeout_file_scope(
                play, node.get("ordered_vars_files") or (), node.get("gather_timeout_template"),
                scoped_options=scoped_options, setup_compile_vars=setup_compile_vars)
            lookups = setup_layers.pop("_setup_controller_lookups", {})
            env_names = lookups.get("env", ())
            if env_names:
                node.setdefault("controller_env", {}).update({
                    name: os.environ[name] for name in sorted(env_names) if name in os.environ
                })
            node["controller_config"].update(_controller_config_values(lookups.get("config", ())))
            if scoped_options:
                setup_scope = setup_layers["gather_setup_scope"]
                setup_scope["controller_lookups"] = {
                    "env": sorted(set(node.pop("_gather_compile_env_names", ())) | set(env_names)),
                    "config": sorted(set(node["controller_config"]) | set(lookups.get("config", ()))),
                    "file": _capture_setup_files(play, lookups.get("file", {})),
                }
            node.update(setup_layers)
        # The standalone file never maps back to ansible-core Task objects
        # (unlike the strategy plugin), so make its identifiers reproducible.
        _assign_stable_uuids(node["tasks"], node["handlers"], uuids)
        plays.append(node)
    return plays, actions


def _compile_gather_timeout(play, variable_manager, loader, compiled_play_vars, hash_scope=None, *, replay_files=False):
    """Validate the play keyword in the same controller scope as Ansible."""
    from ansible.errors import AnsibleError, AnsibleUndefinedVariable
    from jinja2 import UndefinedError

    if _core_version() >= (2, 19):
        from ansible._internal._templating._engine import TemplateEngine as Templar
    else:
        from ansible.template import Templar

    # Validate just the timeout. The other keywords belong to the compiler's
    # normal paths and can depend on inputs it resolves separately.
    timeout_play = type(play)()
    timeout_play.hosts = ["all"]
    timeout_play.gather_timeout = play.gather_timeout
    scope_play = play.copy()
    scope_play.vars = compiled_play_vars
    scope_play.vars_files = []
    if hash_scope is None:
        variables = variable_manager.get_vars(play=scope_play)
    else:
        from ansible.utils.vars import combine_vars

        variables = hash_scope
        for export in _gather_role_exports(_gather_public_roles(play)):
            variables = combine_vars(variables, export)
        variables = combine_vars(variables, variable_manager.extra_vars)
        variables = combine_vars(variables, _gather_selector_magic(play))
        variables["vars"] = dict(variables)
    runtime = _gather_timeout_template(play.gather_timeout, variables)
    if runtime is not None and (runtime.get("controller_wildcard")
                                or runtime.get("computed_vars") and not replay_files):
        roles = list(_gather_public_roles(play))
        available = compiled_play_vars.keys() | _gather_role_defaults(roles).keys()
        for export in _gather_role_exports(roles):
            available.update(export)
        if runtime.get("controller_wildcard"):
            available.update(variable_manager.extra_vars)
            runtime["controller_inputs"].update({
                key: _tag_untrusted(variables[key], template_syntax_only=True)
                for key in sorted(available & variables.keys())
            })
        if runtime.get("computed_vars") and not replay_files:
            runtime["vars"].update({key: _tag_untrusted(variables[key])
                                    for key in sorted(available & variables.keys())})
    try:
        timeout_play.post_validate(Templar(loader=loader, variables=variables))
    except AnsibleError as error:
        cause = error
        while cause is not None and not isinstance(cause, (AnsibleUndefinedVariable, UndefinedError)):
            cause = cause.__cause__ or getattr(cause, "orig_exc", None)
        if runtime is None or cause is None or "controller_inputs" in runtime:
            raise
        runtime["required"] = True
        timeout_play.gather_timeout = None
    result = {"gather_timeout": timeout_play.gather_timeout}
    if runtime is not None:
        result["gather_timeout_template"] = runtime
    return result


def _gather_timeout_template(source, variables):
    """Keep variable expressions that can render without controller calls."""
    from ansible import constants as C
    from .runtime import _GATHER_STRING_METHODS

    if not isinstance(source, str) or not _is_templated(source) or not isinstance(_tag_untrusted(source), str):
        return None
    computed = set()
    dependencies = _gather_timeout_dependencies(source, variables, _GATHER_STRING_METHODS, computed=computed)
    controller_only = dependencies is None
    paths, unknown_lookup = set(), set()
    if controller_only:
        dependencies = _gather_timeout_dependencies(source, variables, _GATHER_STRING_METHODS,
                                                    allow_controller=True, computed=computed, paths=paths,
                                                    unknown_lookup=unknown_lookup)
    if dependencies is None:
        return None
    scope, names = dependencies
    active_scope = dict(scope)
    # Runtime overrides can choose arms that were inactive at compilation.
    alternatives = _gather_timeout_dependencies(source, variables, _GATHER_STRING_METHODS,
                                                 allow_controller=True, computed=computed, retain_mutable=True)
    if alternatives is not None:
        alternative_scope, alternative_names = alternatives
        scope = {**alternative_scope, **scope}
        names |= alternative_names
    if not names and not (computed or unknown_lookup):
        return None
    runtime = {"source": source, "vars": scope, "names": sorted(names),
               "omit_default": getattr(C, "DEFAULT_GATHER_TIMEOUT", None),
               "null_representation": getattr(C, "DEFAULT_NULL_REPRESENTATION", None)}
    if controller_only:
        runtime["controller_inputs"] = active_scope
        runtime["controller_paths"] = sorted(paths, key=repr)
        if unknown_lookup:
            runtime["controller_wildcard"] = True
    if computed:
        runtime["computed_vars"] = True
    return runtime


def _gather_public_roles(play):
    from ansible import constants as C

    core_version = _core_version()
    uses_role_public = _core_version(include_patch=True) >= (2, 16, 3)
    for role in play.get_roles():
        if uses_role_public and not role.public:
            continue
        if not uses_role_public and core_version >= (2, 15) and (C.DEFAULT_PRIVATE_ROLE_VARS or not role.static):
            continue
        yield role


def _gather_role_defaults(roles):
    from ansible.utils.vars import combine_vars

    defaults = {}
    for role in roles:
        defaults = combine_vars(defaults, role.get_default_vars())
    return defaults


def _gather_role_exports(roles):
    from ansible import constants as C

    if _core_version(include_patch=True) >= (2, 16, 3) or not C.DEFAULT_PRIVATE_ROLE_VARS:
        export_args = {"only_exports": True} if _core_version() >= (2, 15) else {}
        for role in roles:
            yield role.get_vars(include_params=False, **export_args)


def _gather_selector_magic(play):
    manager = play.get_variable_manager()
    magic_args = {"include_delegate_to": True} if _core_version() < (2, 15) else {}
    return manager._get_magic_variables(play=play, host=None, task=None, include_hostvars=True, **magic_args)


def _gather_timeout_file_scope(play, entries, runtime, *, scoped_options=None, setup_compile_vars=None):
    """Keep the play layers used by early vars-file and setup option expressions."""
    from ansible import constants as C
    from ansible.utils.vars import combine_vars
    from .runtime import _GATHER_STRING_METHODS, _f_combine, _selector_template_sources, _vars_hash_mapping

    roles = list(_gather_public_roles(play))
    defaults = _gather_role_defaults(roles)
    exports = list(_gather_role_exports(roles))

    play_vars = play.vars or {}
    magic = _gather_selector_magic(play)
    selector_scope = combine_vars(combine_vars(defaults, play_vars), magic)
    timeout_scope = selector_scope
    export_replacements = set()
    for export in exports:
        timeout_scope = combine_vars(timeout_scope, export)
        export_replacements.update(key for key, value in export.items()
                                   if C.DEFAULT_HASH_BEHAVIOUR != "merge" or not isinstance(value, dict))
    selector_names = set()
    computed_selector_names = set()
    timeout_names = set(runtime["names"]) if runtime is not None else set()
    setup_names = set()
    computed = set()
    setup_lookups = {"env": set(), "config": set()}
    setup_sources = [source for source, _, _ in _selector_template_sources(scoped_options or {})]
    lookup_scope = combine_vars(defaults, setup_compile_vars or play_vars)
    for layer in (*exports, play.get_variable_manager().extra_vars, magic):
        lookup_scope = combine_vars(lookup_scope, layer)
    for source in setup_sources:
        dependencies = _gather_timeout_dependencies(
            source, timeout_scope, _GATHER_STRING_METHODS, allow_controller=True,
            computed=computed, retain_mutable=True)
        if dependencies is not None:
            setup_names.update(dependencies[1])
        _gather_timeout_dependencies(
            source, lookup_scope, _GATHER_STRING_METHODS, allow_controller=True,
            computed=computed, lookups=setup_lookups)
    file_aliases = {}
    file_names = set()
    file_values = {}
    merge_hashes = C.DEFAULT_HASH_BEHAVIOUR == "merge"
    for entry in entries:
        for candidate in entry.get("controller_candidates", {}).values():
            selector_names.update(name for name, _ in candidate["paths"])
        for source in entry.get("names", ()):
            dependencies = _gather_timeout_dependencies(
                source, selector_scope, _GATHER_STRING_METHODS, selector=True, allow_controller=True,
                computed=computed_selector_names, retain_mutable=True)
            if dependencies is not None:
                selector_names.update(dependencies[1])
        static = "static_vars" in entry
        files = [entry["static_vars"]] if static else entry["files"].values()
        for contents in files:
            if not isinstance(contents, list):
                continue
            for mapping in contents:
                file_names.update(mapping)
                for key, value in mapping.items():
                    if setup_sources and key not in export_replacements and key not in magic:
                        values = file_values.setdefault(key, [])
                        if static:
                            # A static vars file always overlays earlier candidates.
                            if merge_hashes and _vars_hash_mapping(value):
                                values[:] = [_f_combine(previous, value, recursive=True)
                                             for previous in values if _vars_hash_mapping(previous)]
                            else:
                                values.clear()
                        values.append(value)
                    for source, _, _ in _selector_template_sources(value):
                        file_aliases.setdefault(key, set()).add(source)
    if setup_sources:
        # File lookups can refer to explicitly authored assets in any reachable
        # branch. Environment and config capture still follows the build scope.
        file_lookups = {"file": {}}
        for source in setup_sources:
            _gather_timeout_dependencies(
                source, lookup_scope, _GATHER_STRING_METHODS, allow_controller=True,
                computed=computed, retain_mutable=True, lookups=file_lookups, alternate_values=file_values)
        setup_lookups.update(file_lookups)
    if computed_selector_names:
        selector_names.update(defaults)
    for names, scope, shadowed in (
        (selector_names, selector_scope, {}),
        (timeout_names, timeout_scope, export_replacements),
        (setup_names, timeout_scope, export_replacements),
    ):
        pending = list(names)
        while pending:
            key = pending.pop()
            sources = set() if key in shadowed else set(file_aliases.get(key, ()))
            value = scope.get(key)
            sources.update(source for source, _, _ in _selector_template_sources(_tag_untrusted(value)))
            for source in sources:
                dependencies = _gather_timeout_dependencies(
                    source, {}, _GATHER_STRING_METHODS, allow_controller=True, retain_mutable=True)
                if dependencies is not None:
                    new_names = dependencies[1] - names
                    names.update(new_names)
                    pending.extend(new_names)
    if runtime is not None:
        runtime["names"] = sorted(timeout_names)
        runtime["file_names"] = sorted(timeout_names & file_names)
        # Vars files are replayed before setup. Do not reuse a variable from
        # the compiler's default selection when the run picks a different file.
        runtime["vars"] = {key: value for key, value in runtime["vars"].items() if key not in file_names}
        runtime["play_vars"] = _tag_untrusted(play_vars)
        runtime["timeout_defaults"] = _tag_untrusted(
            {key: value for key, value in defaults.items() if runtime.get("computed_vars") or key in timeout_names})
        runtime["role_exports"] = _tag_untrusted([
            {key: value for key, value in export.items() if runtime.get("computed_vars") or key in timeout_names}
            for export in exports
        ])
    result = {
        "vars_file_defaults": _tag_untrusted({key: defaults[key] for key in sorted(selector_names & defaults.keys())}),
        "vars_file_magic": _tag_untrusted({key: magic[key] for key in sorted(selector_names & magic.keys())}),
    }
    if scoped_options:
        result["_setup_controller_lookups"] = setup_lookups
        result["gather_setup_scope"] = _tag_untrusted({
            "defaults": {key: value for key, value in defaults.items() if computed or key in setup_names},
            "role_exports": [
                {key: value for key, value in export.items() if computed or key in setup_names}
                for export in exports
            ],
            "magic": {key: value for key, value in magic.items() if computed or key in setup_names},
            "task_search_path": (play.get_search_path() if hasattr(play, "get_search_path")
                                 else [play._loader.get_basedir()]),
        })
    return result


def _capture_setup_files(play, terms_by_alias):
    """Resolve literal early setup file lookups using the controller search path."""
    from ansible.errors import AnsibleError
    from ansible.plugins import loader as plugin_loader
    from ansible.plugins.lookup import file as builtin_file

    if not terms_by_alias:
        return {}
    loader = play._loader
    plugin = plugin_loader.lookup_loader.get("ansible.builtin.file", loader=loader)
    search_path = play.get_search_path() if hasattr(play, "get_search_path") else [loader.get_basedir()]
    variables = {"ansible_search_path": search_path}
    plugin_dirs = [loader.get_basedir(), *(role._role_path for role in (play.roles or ())
                                          if role._role_path and not role._role_collection)]
    overrides_file = any(os.path.isfile(os.path.join(root, "lookup_plugins", "file.py")) for root in plugin_dirs)
    builtin_path = os.path.realpath(builtin_file.__file__)
    captured = {}
    for alias, names in sorted(terms_by_alias.items()):
        if alias != "ansible.builtin.file":
            resolved = plugin_loader.lookup_loader.find_plugin_with_context(alias).plugin_resolved_path
            if overrides_file or not resolved or os.path.realpath(resolved) != builtin_path:
                continue
        files = captured[alias] = {}
        for name in sorted(names):
            try:
                files[name], = plugin.run([name], variables=variables, lstrip=False, rstrip=False)
            except (AnsibleError, OSError):
                # Missing terms fail only if the runner actually selects them.
                continue
    return captured


def _gather_timeout_dependencies(source, variables, scalar_methods=(), *,
                                 selector=False, allow_controller=False, computed=None, paths=None,
                                 unknown_lookup=None, retain_mutable=False, lookups=None, alternate_values=None,
                                 vars_lookup_allowed=None):
    from ansible import constants as C
    from jinja2 import Environment, TemplateSyntaxError, nodes

    from .runtime import (_is_literal_vars_lookup, _selector_input_paths, _selector_projection_cycle, _selector_scope,
                          _selector_template_sources, _setup_builtin_lookup)

    env = Environment()
    resolve_aliases = computed is not None or unknown_lookup is not None
    key_scope = {key: _tag_untrusted(value, template_syntax_only=True) if isinstance(value, str) else value
                 for key, value in variables.items()}
    key_scope["__ansiroll_controller_config"] = {"DEFAULT_JINJA2_NATIVE": getattr(C, "DEFAULT_JINJA2_NATIVE", None)}
    pending = [(source, (), None, ())]
    scope = {}
    names = set()
    seen = set()
    while pending:
        source, remaining, origin, ancestors = pending.pop()
        if _selector_projection_cycle(origin, remaining, ancestors):
            if retain_mutable:
                # Runtime checks cycles on the selected path. Keep scanning its siblings.
                continue
            return None
        ancestors = (*ancestors, (origin, remaining))
        try:
            expression = env.parse(source)
        except TemplateSyntaxError:
            if retain_mutable:
                continue
            return None
        analysis = _selector_scope(expression, key_scope, retain_mutable=retain_mutable)
        for call in analysis[2]:
            method = call.node
            if not allow_controller and not (
                isinstance(method, nodes.Getattr) and method.attr in scalar_methods
                or selector and _is_literal_vars_lookup(call)
                and (vars_lookup_allowed is None or vars_lookup_allowed(call.args[0].value))
            ):
                return None
            if (lookups is not None and isinstance(method, nodes.Name) and method.name in ("lookup", "query", "q")
                    and call.args and isinstance(call.args[0], nodes.Const) and isinstance(call.args[0].value, str)):
                alias = call.args[0].value
                plugin = _setup_builtin_lookup(alias)
                if plugin in lookups:
                    terms = lookups[plugin].setdefault(alias, set()) if plugin == "file" else lookups[plugin]
                    terms.update(arg.value for arg in call.args[1:]
                                 if isinstance(arg, nodes.Const) and isinstance(arg.value, str))
        for name, path in _selector_input_paths(expression, remaining, key_scope, computed, unknown_lookup,
                                                resolve_aliases=resolve_aliases, analysis=analysis,
                                                retain_mutable=retain_mutable):
            if name == "omit" or (name, path) in seen:
                continue
            if paths is not None:
                paths.add((name, path))
            seen.add((name, path))
            names.add(name)
            for value in (alternate_values or {}).get(name, ()):
                pending.extend((alias, suffix, (name, location), ancestors)
                               for alias, suffix, location in _selector_template_sources(value, path))
            if name not in variables:
                continue
            value = variables[name]
            container = (selector or path or allow_controller) and isinstance(value, (dict, list, tuple))
            if not container and value is not None and not isinstance(value, (str, int, float, bool)):
                if retain_mutable:
                    continue
                return None
            scope[name] = _tag_untrusted(value, template_syntax_only=allow_controller)
            pending.extend((alias, suffix, (name, location), ancestors)
                           for alias, suffix, location in _selector_template_sources(scope[name], path))
    return scope, names


def _playbook_read_path(path):
    if _core_version() < (2, 19):
        from ansible.module_utils.common.text.converters import to_bytes

        return to_bytes(path)
    return path


def _make_rewriting_loader(DataLoader):
    """Read legacy playbook and task includes using their modern keywords."""
    import sys

    from ansible.playbook import Playbook
    from ansible.playbook.helpers import load_list_of_tasks
    from ansible.playbook.role import Role

    playbook_reader = Playbook._load_playbook_data.__code__
    role_reader = Role._load_role_yaml.__code__
    task_readers = {load_list_of_tasks.__code__, _expand_include_tasks.__code__}

    class RewritingDataLoader(DataLoader):
        def __init__(self):
            super().__init__()
            self.on_playbook_open = None
            self._deferred_import_fields = {}

        def _get_file_contents(self, file_name):
            observe = self.on_playbook_open
            if observe is None:
                return super()._get_file_contents(file_name)
            self.on_playbook_open = None

            from ansible.errors import AnsibleFileNotFound, AnsibleParserError

            # Match Ansible's filename representation and decryption on either
            # side of the loader's switch to tagged source data.
            path = _playbook_read_path(self.path_dwim(file_name))
            try:
                with open(path, "rb") as stream:
                    observe(path, os.fstat(stream.fileno()))
                    data = stream.read()
            except FileNotFoundError as ex:
                raise AnsibleFileNotFound("Unable to retrieve file contents", file_name=file_name) from ex
            except OSError as ex:
                raise AnsibleParserError("An error occurred while trying to read the file %r: %s" %
                                         (file_name, ex)) from ex
            if isinstance(path, bytes):
                return self._decrypt_if_vault_data(data, path)

            from ansible._internal._datatag._tags import Origin

            return self._decrypt_if_vault_data(Origin(path=path).tag(data))

        def load_from_file(self, *args, **kwargs):
            # Playbooks, task files, and vars files can have the same YAML shape.
            reader = sys._getframe(1).f_code
            playbook = reader is playbook_reader
            role_tasks = reader is role_reader and sys._getframe(1).f_locals.get("subdir") in ("tasks", "handlers")
            data = super(RewritingDataLoader, self).load_from_file(*args, **kwargs)
            if not (playbook or role_tasks or reader in task_readers):
                return data
            return _rewrite_includes(data, playbook=playbook, defer_import_fields=self._defer_import_fields)

        def _defer_import_fields(self, entry):
            try:
                from ansible.template import is_trusted_as_template, trust_as_template
            except ImportError:
                return
            from uuid import uuid4

            def templated(value):
                return (isinstance(value, str) and is_trusted_as_template(value)
                        and any(token in value for token in ("{{", "{%", "{#")))

            # The import label is never passed to the child play.
            if templated(entry.get("name")):
                del entry["name"]

            # Core 2.19+ validates the import before it loads the child.
            # Pass opaque values through that step and restore their original
            # trusted strings after Ansible has propagated them to the play.
            for field in ("tags", "when"):
                original = entry.get(field)
                values = original if isinstance(original, list) else [original]
                if not any(templated(value) for value in values):
                    continue
                if field == "tags" and isinstance(original, str):
                    values = [trust_as_template(tag.strip()) for tag in original.split(",")]
                deferred = []
                for value in values:
                    if templated(value):
                        marker = "__ansiroll_import_" + uuid4().hex
                        self._deferred_import_fields[marker] = value
                        deferred.append(marker)
                    else:
                        deferred.append(value)
                entry[field] = deferred

        def restore_legacy_import_fields(self, play):
            if not self._deferred_import_fields:
                return
            fields = [(play, "_tags"), (play, "_included_conditional")]
            fields.extend((node, "_when") for node in (*play.pre_tasks, *play.roles, *play.tasks, *play.post_tasks))
            for node, field in fields:
                values = getattr(node, field, None)
                if isinstance(values, list):
                    restored = [self._deferred_import_fields.get(value, value) if isinstance(value, str) else value
                                for value in values]
                    if restored != values:
                        setattr(node, field, restored)

    return RewritingDataLoader()


_TASK_LIST_KEYS = ("tasks", "pre_tasks", "post_tasks", "handlers", "block", "rescue", "always")
_PLAYBOOK_IMPORT_KEYS = ("import_playbook", "ansible.builtin.import_playbook", "ansible.legacy.import_playbook")


def _rewrite_playbook_include(item):
    from ansible.errors import AnsibleParserError
    from ansible.parsing.splitter import parse_kv, split_args

    modern = next((key for key in _PLAYBOOK_IMPORT_KEYS if key in item), None)
    if modern:
        raise AnsibleParserError(f"conflicting playbook include keys: include and {modern}", obj=item)

    include = item["include"]
    parts = split_args(include)
    filename = parts[0].strip() if parts else ""
    if not filename:
        raise AnsibleParserError("legacy playbook include must specify a filename", obj=item)

    rewritten = copy(item)
    del rewritten["include"]
    if len(parts) == 1 and filename == include:
        rewritten["import_playbook"] = include
        return rewritten

    inline = " ".join(parts[1:])
    params = parse_kv(inline)
    # Unassigned tokens overwrite even an explicit _raw_params assignment.
    if "_raw_params" in params and parse_kv(inline + " _raw_params=")["_raw_params"]:
        raise AnsibleParserError("legacy playbook include parameters must use key=value", obj=item)
    if len(parts) > 1 and "vars" in item:
        raise AnsibleParserError("conflicting inline parameters and vars on legacy playbook include", obj=item)

    # Splitting a YAML string can drop its template trust on Core 2.19+.
    try:
        from ansible.template import is_trusted_as_template, trust_as_template
    except ImportError:
        pass
    else:
        if is_trusted_as_template(include):
            filename = trust_as_template(filename)
            params = {key: trust_as_template(value) for key, value in params.items()}
    rewritten["import_playbook"] = filename
    if "tags" in params:
        inline_tags = params.pop("tags")
        # Legacy Ansible applies tag declarations in YAML key order.
        last_tag_source = next(key for key in reversed(item) if key in ("include", "tags"))
        if last_tag_source == "include":
            rewritten["tags"] = inline_tags
    if params:
        rewritten["vars"] = params
    return rewritten


def _rewrite_includes(data, *, playbook=False, defer_import_fields=None):
    # Keep Ansible's source metadata when rewriting task or playbook mappings.
    if not isinstance(data, list):
        return data
    for index, item in enumerate(data):
        if not isinstance(item, dict):
            continue
        for k in _TASK_LIST_KEYS:
            _rewrite_includes(item.get(k))
        if "include" in item and isinstance(item.get("include"), str):
            if playbook:
                # The original mapping may also be referenced via a YAML alias.
                rewritten = _rewrite_playbook_include(item)
                if defer_import_fields is not None:
                    defer_import_fields(rewritten)
                data[index] = rewritten
                continue
            dynamic = any(k == "loop" or k.startswith("with_") or k == "loop_with" for k in item)
            new_key = "include_tasks" if dynamic else "import_tasks"
            items = [(new_key if k == "include" else k, v) for k, v in item.items()]
            item.clear()
            item.update(items)
    return data


def _convert_play(play, actions, basedir=None, only_tags=None, skip_tags=None,
                  all_vars=None, runtime_writes=None, gather_facts=None):
    from ansible import constants as C
    from .runtime import _selector_template_sources

    if basedir is None:
        try:
            basedir = play._loader.get_basedir()
        except Exception:
            basedir = os.getcwd()
    unresolved_vars_files = []
    gather = gather_facts
    if gather is None:
        gather = play.gather_facts
        if gather is None:
            gather = C.DEFAULT_GATHERING != "explicit"
    setup_defaults = _setup_module_defaults(play, "ansible.builtin.setup") if gather else []
    gather_defaults = _setup_module_defaults(play, "ansible.builtin.gather_facts") if gather else []
    if (setup_defaults or gather_defaults) and _core_version() >= (2, 19):
        explicit = {
            key for key in ("fact_path", "gather_subset", "gather_timeout")
            if key in (play.get_ds() or {}) and _known_setup_arg(getattr(play, key, None))
        }
        gather_defaults = _prune_setup_defaults(gather_defaults, explicit)
        # A gather_facts argument overrides the setup default when Core
        # forwards it. Templated mappings can replace any earlier value.
        known_gather_args = {}
        for layer in gather_defaults:
            if isinstance(layer, dict):
                known_gather_args.update(layer)
            else:
                known_gather_args.clear()
        setup_overrides = explicit | {
            key for key, value in known_gather_args.items() if key != "parallel" and _known_setup_arg(value)
        }
        setup_defaults = _prune_setup_defaults(setup_defaults, setup_overrides)
    vars_file_entries = _as_list(getattr(play, "vars_files", None))
    _apply_force_handlers_default(play)
    blocks = play.compile()
    handler_blocks = _handler_blocks(play)
    include_replay = (any(_is_templated(filename) for entry in vars_file_entries for filename in _as_list(entry))
                      and _has_dynamic_include(blocks + handler_blocks))
    replay_order = any(_is_templated(filename)
                       for entry in vars_file_entries[:-1]
                       for filename in _as_list(entry))
    scoped_options = {
        key: value for key in ("fact_path", "gather_subset")
        if any(_selector_template_sources(value := _tag_untrusted(getattr(play, key, None))))
    }
    default_sources = _tag_untrusted(setup_defaults + gather_defaults)
    if any(_selector_template_sources(default_sources)):
        scoped_options["module_defaults"] = default_sources
    early_setup = (play.gather_facts is not False
                   and (play.gather_facts or C.DEFAULT_GATHERING != "explicit")
                   and (scoped_options or _is_templated(play.gather_timeout)))
    ordered_vars_files = [] if gather_facts is None and (replay_order or early_setup or include_replay) else None
    order_deferred = {}
    hash_scope = {} if ordered_vars_files is not None and C.DEFAULT_HASH_BEHAVIOUR == "merge" else None
    controller_vars_files = gather_facts is not None and _has_templated_vars_files(play)
    tag_vars = all_vars
    if controller_vars_files:
        # A hostless compile can select a different file than any given host.
        # Compile the common task graph without those file contents.
        scope = play.copy()
        scope.vars_files = []
        all_vars = scope.get_variable_manager().get_vars(play=scope)
    else:
        scope = play
    play_vars = _resolved_play_vars(
        scope, all_vars, basedir, unresolved_vars_files, ordered_vars_files, order_deferred, hash_scope)
    deferred = _deferred_vars_files(play, basedir, unresolved_vars_files)
    for index, (selected, checked_paths, controller_candidates) in order_deferred.items():
        deferred[index]["files"].update(selected)
        deferred[index].setdefault("checked_paths", {}).update(checked_paths)
        if controller_candidates:
            deferred[index]["controller_candidates"] = controller_candidates
        if selected:
            deferred[index]["has_compile_selection"] = True
    ordered_writes = None
    ordered_lookup_sources = []
    if ordered_vars_files and deferred:
        ordered_writes, ordered_lookup_sources = _ordered_vars_file_inputs(
            [[_tag_untrusted(play.vars or {})], *ordered_vars_files], deferred, order_deferred)
    hosts = play.hosts
    if isinstance(hosts, list):
        hosts = ",".join(str(h) for h in hosts)
    known_writes = set(runtime_writes or ())
    manager = play.get_variable_manager()
    # Strategy compilation has no host context. Values left by earlier plays
    # can still override these compile-time play vars on individual hosts.
    for cache_name in ("_vars_cache", "_nonpersistent_fact_cache"):
        for host_vars in getattr(manager, cache_name, {}).values():
            known_writes.update(host_vars)
    includes = _IncludeVariables(play_vars, all_vars, known_writes, controller_execution=gather_facts is not None)
    includes.tag_vars = tag_vars
    includes.incomplete = controller_vars_files or any(
        index not in order_deferred or entry.get("unmodeled") for index, entry in enumerate(deferred))
    includes.unresolved_vars_file = include_replay and any(
        not selected and not checked for selected, checked, _ in order_deferred.values())
    includes.vars_file_writes = ordered_writes if ordered_writes is not None else {
        key for entry in deferred for data in entry["files"].values() if isinstance(data, list)
        for mapping in data for key in mapping
    }
    if include_replay and ordered_vars_files and deferred:
        includes.vars_file_plan = (play.vars or {}, [
            deferred[entry] if isinstance(entry, int) else entry
            for entry in ordered_vars_files
        ])
    includes.record_writes(blocks + handler_blocks)
    while True:
        INCLUDED_TASKS.clear()
        _INCLUDE_STACK.clear()
        _INCLUDE_ROLE_PARENTS.clear()
        _INCLUDE_IDS[0] = 0
        initial_writes = includes.runtime_writes.copy()
        includes.variant_writes.clear()
        includes.resolved_template = False
        play_actions = set()
        tasks = []
        for block in blocks:
            node = _convert_node(block, play_actions, basedir, only_tags=only_tags,
                                 skip_tags=skip_tags, includes=includes)
            if node:
                tasks.append(node)
        handlers = _convert_handlers(handler_blocks, play_actions, basedir, includes)
        includes.runtime_writes.update(includes.variant_writes)
        # Includes can expose additional writes, including writes that precede
        # another include on a later loop iteration. Revisit provisional paths
        # when the set grows, keeping only the final graph and task IDs.
        if not includes.resolved_template or initial_writes == includes.runtime_writes:
            break
    actions.update(play_actions)
    if runtime_writes is not None:
        runtime_writes.update(includes.runtime_writes | includes.variant_writes)
    _assign_runtime_ids(tasks, handlers)
    if gather:
        actions.add("ansible.builtin.setup")  # implicit fact gathering needs the module
    core_version = _core_version()
    result = {
        "name": play.name or "",
        "hosts": hosts,
        "jinja_plugins": _collect_jinja_plugins(play, basedir),
        "gather_facts": bool(gather),
        "smart_gathering": gather_facts is None and C.DEFAULT_GATHERING == "smart",
        "gather_when": _conditions(getattr(play, "_included_conditional", None)),
        "gather_no_log": getattr(play, "no_log", False),
        "error_on_missing_handler": C.ERROR_ON_MISSING_HANDLER,
        "allow_broken_conditionals": (
            core_version >= (2, 19)
            and C.config.get_config_value("ALLOW_BROKEN_CONDITIONALS")
        ),
        "fact_schema": "%d.%d" % core_version,
        "environment": _as_list(getattr(play, "environment", None)) or None,
        "check_mode": getattr(play, "check_mode", None),
        "become": bool(play.become),
        "become_user": getattr(play, "become_user", None),
        "force_handlers": bool(getattr(play, "force_handlers", False)),
        "ignore_errors": getattr(play, "ignore_errors", None),
        "vars": {} if controller_vars_files else _tag_untrusted(play_vars),
        "playbook_dir": basedir,
        "tasks": tasks,
        "handlers": handlers,
    }
    if deferred:
        result["deferred_vars_files"] = deferred
    if controller_vars_files:
        result["controller_vars_files"] = True
    if gather:
        setup_options = {
            name: value
            for name in ("gather_subset", "fact_path")
            if (value := getattr(play, name, None)) is not None
        }
        # Older cores expose their default subset on the loaded Play. Leave
        # the equivalent setup default implicit when the play did not set it.
        play_data = play.get_ds() or {}
        if (not (setup_defaults or gather_defaults) and setup_options.get("gather_subset") == ["all"]
                and "gather_subset" not in play_data):
            del setup_options["gather_subset"]
        if setup_defaults:
            result["gather_setup_defaults"] = _tag_untrusted(setup_defaults)
        if gather_defaults:
            result["gather_action_defaults"] = _tag_untrusted(gather_defaults)
        if setup_defaults or gather_defaults:
            if "gather_timeout" not in play_data and play.gather_timeout is not None:
                result["gather_timeout"] = play.gather_timeout
        if setup_options:
            result["gather_setup_options"] = _tag_untrusted(setup_options)
        if gather_facts is None and scoped_options:
            result["_gather_setup_scoped"] = scoped_options
            result["_gather_setup_compile_vars"] = play_vars
    # Retain authored selectors and compile-selected definitions, including
    # definitions needed during ordered replay before later files shadow them.
    template_files = []
    written = includes.runtime_writes | includes.vars_file_writes
    assertion_vars = {
        name: value for name, value in result["vars"].items()
        if isinstance(value, (dict, list, tuple)) and not _can_write_var(written, name)
    } if not includes.incomplete else {}
    unstable_assertion_vars = written | manager.extra_vars.keys()
    lookup_sources = {
        **result,
        "gather_when": [_lookup_expression_source(cond, _LookupCondition) for cond in result["gather_when"]],
        "tasks": _selected_include_lookup_nodes(
            result["tasks"], template_files, assertion_vars, unstable_assertion_vars),
        "handlers": _selected_include_lookup_nodes(
            result["handlers"], template_files, assertion_vars, unstable_assertion_vars),
        "deferred_vars_files": [entry["names"] for entry in deferred],
        "ordered_vars_file_inputs": ordered_lookup_sources,
    }
    lookup_sources.pop("gather_setup_options", None)
    lookup_sources.pop("_gather_setup_scoped", None)
    lookup_sources.pop("gather_setup_defaults", None)
    lookup_sources.pop("gather_action_defaults", None)
    lookup_sources.pop("_gather_setup_compile_vars", None)
    lookup_sources.pop("jinja_plugins", None)
    lookups = _controller_lookup_names(lookup_sources, template_files=template_files)
    names = lookups["env"]
    if "_gather_setup_scoped" in result:
        result["_gather_compile_env_names"] = sorted(names)
    if names:
        result["controller_env"] = {
            name: os.environ[name] for name in sorted(names) if name in os.environ
        }
    from ansible import constants as C

    config_names = lookups["config"]
    config_names.update(("ALLOW_BROKEN_CONDITIONALS", "DEFAULT_JINJA2_NATIVE",
                         "INJECT_FACTS_AS_VARS", "DEFAULT_HASH_BEHAVIOUR"))
    if core_version < (2, 19):
        config_names.update(("DEFAULT_NULL_REPRESENTATION", "STRING_TYPE_FILTERS"))
    if setup_defaults or gather_defaults:
        config_names.add("DEFAULT_GATHER_SUBSET")
    if core_version >= (2, 19):
        config_names.add("DISPLAY_TRACEBACK")
    else:
        config_names.add("DEFAULT_NULL_REPRESENTATION")
    controller_config = _controller_config_values(config_names)
    if core_version < (2, 19) and controller_config.get("DEFAULT_JINJA2_NATIVE") is True:
        from jinja2.nativetypes import NativeEnvironment

        # The artifact's bundled Jinja may have different buffer semantics.
        controller_config["ansiroll_native_capture"] = hasattr(NativeEnvironment, "concat")
    from ansible.plugins.loader import connection_loader

    restricted = set(C.RESTRICTED_RESULT_KEYS).union(C.COMMON_CONNECTION_VARS)
    if core_version < (2, 21):
        restricted.update(getattr(C, "INTERNAL_RESULT_KEYS", ()))
    for aliases in C.MAGIC_VARIABLE_MAPPING.values():
        restricted.update(aliases)
    controller_config["ansiroll_restricted_facts"] = sorted(restricted)
    controller_config["ansiroll_connection_fact_prefixes"] = sorted({
        "ansible_%s_" % os.path.splitext(os.path.basename(path))[0]
        for path in connection_loader.all(path_only=True)
    })
    result["controller_config"] = controller_config
    if gather_facts is None and gather and "gather_timeout" in (play.get_ds() or {}):
        result["_gather_compile_vars"] = play_vars
        result["_gather_hash_scope"] = hash_scope
    if ordered_vars_files and unresolved_vars_files:
        for entry in deferred:
            entry["glob_patterns"] = {
                name: _vars_file_glob_pattern(name) for name in entry["names"]
                if _is_templated(name) and name not in entry.get("unmodeled", ())
            }
        result["ordered_vars_files"] = [
            deferred[entry] if isinstance(entry, int) else {"static_vars": entry}
            for entry in ordered_vars_files
        ]
        result["vars_file_play_vars"] = _tag_untrusted(play.vars or {})
        result["ordered_vars_file_mutable_names"] = sorted(ordered_writes or ())
    return result


def _ordered_vars_file_inputs(ordered, deferred, compile_selections):
    from ansible.constants import DEFAULT_HASH_BEHAVIOUR
    from .runtime import _GATHER_STRING_METHODS, _selector_template_sources

    merge = DEFAULT_HASH_BEHAVIOUR == "merge"
    rewritten, selector_reads, mutable = set(), set(), set()
    sources = []

    def alias_reads(value):
        for source, _, _ in _selector_template_sources(value):
            dependencies = _gather_timeout_dependencies(
                source, {}, _GATHER_STRING_METHODS, allow_controller=True, retain_mutable=True)
            if dependencies is not None:
                yield from dependencies[1]

    for slot in reversed(ordered):
        if isinstance(slot, int):
            entry = deferred[slot]
            definitions = {}
            for contents in entry["files"].values():
                if isinstance(contents, list):
                    for mapping in contents:
                        for key, value in mapping.items():
                            definitions.setdefault(key, []).append(value)
                            if key not in rewritten:
                                mutable.add(key)
            # A launch-selected file can supply aliases used by later selectors.
            # Follow those references, but collect lookups only from eligible
            # mappings that were actually selected during compilation.
            pending = list(selector_reads & definitions.keys())
            while pending:
                key = pending.pop()
                for value in definitions[key]:
                    new_reads = set(alias_reads(value)) - selector_reads
                    selector_reads.update(new_reads)
                    pending.extend(new_reads & definitions.keys())
            mappings = next(iter(compile_selections.get(slot, ({},))[0].values()), [])
        else:
            mappings = slot
        for mapping in reversed(mappings):
            visible = {key: value for key, value in mapping.items()
                       if key in selector_reads or key not in rewritten}
            sources.append(visible)
            replaced = {key for key, value in mapping.items()
                        if not merge or not isinstance(value, dict) or value.keys() in (
                            {"__ansiroll_unsafe__"}, {"__ansiroll_vault__"})}
            if not isinstance(slot, int):
                selector_reads.difference_update(replaced)
                rewritten.update(replaced)
            for value in visible.values():
                selector_reads.update(alias_reads(value))
        if isinstance(slot, int):
            for source in entry["names"]:
                dependencies = _gather_timeout_dependencies(
                    source, {}, _GATHER_STRING_METHODS, selector=True, allow_controller=True, retain_mutable=True)
                if dependencies is not None:
                    selector_reads.update(dependencies[1])
    return mutable, sources


def _selected_include_lookup_nodes(nodes, template_files, assertion_vars=None, unstable_assertion_vars=frozenset(),
                                   *, block_assertions=None):
    """Controller values are captured for tasks selected at build time."""
    selected = []
    for node in nodes:
        node = dict(node)
        scoped_assertions = assertion_vars
        unstable = unstable_assertion_vars.union(*(node.get(key) or {} for key in (
            "role_params", "include_params", "apply_vars", "role_magic",
        )))
        task_vars = node.get("vars") or {}
        if node.get("tasks_ref"):
            unstable = {None}
        elif node.get("loop") is not None:
            index = node.get("index_var")
            if isinstance(index, dict) and index.keys() == {"__ansiroll_unsafe__"}:
                index = index["__ansiroll_unsafe__"]
            names = (node.get("loop_var") or "item",) + ((index,) if index not in (None, "") else ())
            if all(isinstance(name, str) and name.isidentifier() for name in names):
                unstable = unstable.union(_loop_binding_names(names[0], index, node.get("loop_extended")))
            else:
                unstable = {None}
        if None in unstable:
            scoped_assertions = None
        elif scoped_assertions:
            shadowed = unstable.union(task_vars, node.get("role_vars") or {})
            if shadowed & scoped_assertions.keys():
                scoped_assertions = {key: value for key, value in scoped_assertions.items() if key not in shadowed}
        if "include_selector" in node:
            node["tasks"] = [branch for branch in node["tasks"]
                             if branch["include_build_selected"]]
        nested_block_assertions = block_assertions
        if node.get("type") == "block" and task_vars:
            nested_block_assertions = {**(block_assertions or {}), **task_vars}
        for key in ("block", "rescue", "always", "tasks", "handlers"):
            if node.get(key):
                node[key] = _selected_include_lookup_nodes(
                    node[key], template_files, scoped_assertions, unstable, block_assertions=nested_block_assertions)
        for key in ("when", "changed_when", "failed_when", "until", "loop_break_when"):
            if node.get(key):
                node[key] = [_lookup_expression_source(cond, _LookupCondition) for cond in node[key]]
        args = node.get("args") or {}
        baked = node.pop("_baked", None)
        if baked and node.get("special") == "template":
            unresolved = bool(node.get("_baked_tree") or node.get("_baked_absolute_tree"))
            template_files.extend((source, args, unresolved) for source in baked.values() if isinstance(source, str))
        if node.get("special") == "assert":
            if "that" in args:
                node["args"] = {**args, "that": [_lookup_expression_source(cond, _LookupAssertion)
                                               for cond in args["that"]]}
            # Block and task mappings outrank ordinary play and role variables,
            # but a later write or a higher-precedence override can replace them.
            candidates = {**(scoped_assertions or {}), **(block_assertions or {}), **task_vars}
            assertion_bindings = {
                key: value for key, value in candidates.items()
                if isinstance(value, (dict, list, tuple)) and not _can_write_var(unstable, key)
            }
            indirect = _indirect_assert_lookup_sources(args, assertion_bindings)
            if indirect:
                node["_assert_lookup_conditions"] = indirect
        elif node.get("special") == "debug" and "var" in args:
            node["args"] = {**args, "var": _lookup_expression_source(args["var"])}
        selected.append(node)
    return selected


class _LookupExpression(str):
    """A source whose rendered output is evaluated as an expression."""


class _LookupCondition(_LookupExpression):
    """A condition subject to the runtime's whole-template string guard."""


class _LookupAssertion(_LookupCondition):
    """An assertion condition can also render to a list of conditions."""


class _LookupIndirectAssertion(_LookupAssertion):
    """A condition read through a proven assertion argument binding."""


def _lookup_expression_source(value, source_type=_LookupExpression):
    if isinstance(value, dict) and value.keys() == {"__ansiroll_trusted_condition__"}:
        value = value["__ansiroll_trusted_condition__"]
    if isinstance(value, str) and not getattr(value, "__UNSAFE__", False):
        return source_type(value)
    return value


def _indirect_assert_lookup_sources(args, variables):
    if not variables:
        return []
    from .runtime import _bare_template_expression

    explicit = "that" in args
    references = args.get("that") if explicit else args.get("_variable_params")
    if references is None and set(args) == {"_raw_params"}:
        references = args["_raw_params"]
    sources = []
    for raw in _as_list(references):
        source = _lookup_expression_source(raw)
        if not isinstance(source, _LookupExpression):
            continue
        value = variables.get(_bare_template_expression(source))
        if explicit and not isinstance(value, (list, tuple)):
            continue  # A whole assertion template rejects a rendered string.
        if not explicit:
            value = value.get("that") if isinstance(value, dict) else None
        sources.extend(_lookup_expression_source(cond, _LookupIndirectAssertion) for cond in _as_list(value))
    return sources


def _apply_force_handlers_default(play):
    """Resolve an unset ``force_handlers`` from Ansible's configuration.

    ``Play.force_handlers`` defaults to the ``--force-handlers`` CLI argument,
    whose own default is ``DEFAULT_FORCE_HANDLERS`` (ANSIBLE_FORCE_HANDLERS /
    ansible.cfg). ``ansiroll compile`` has no Ansible CLI context, so apply
    that configured default before ``play.compile()`` wraps each section in a
    block whose ``always`` flushes handlers.
    """
    try:
        if getattr(play, "force_handlers", None) is not None:
            return
        from ansible import constants as C
        play.force_handlers = bool(C.DEFAULT_FORCE_HANDLERS)
    except Exception:
        pass


def _known_setup_arg(value):
    from .runtime import _selector_template_sources

    return value is not None and not any(_selector_template_sources(_tag_untrusted(value)))


def _prune_setup_defaults(layers, overrides):
    return [{key: value for key, value in layer.items() if key not in overrides}
            if isinstance(layer, dict) else layer for layer in layers]


def _setup_module_defaults(play, action):
    defaults = {}
    layers = play.module_defaults or ()
    if isinstance(layers, dict):
        layers = (layers,)
    for layer in layers:
        defaults.update(layer)
    groups = (getattr(play, "_action_groups", None) or {}).get(action, ())
    inherited = [value for key, value in defaults.items() if key.startswith("group/") and key[6:] in groups]
    if _core_version() < (2, 12):
        short = action.rsplit(".", 1)[-1]
        inherited.append(defaults.get(short))
        if short == "setup":
            inherited.append(defaults.get("ansible.legacy.setup"))
    else:
        inherited.append(defaults.get(action))
    return [entry for entry in inherited if entry]


def _controller_lookup_names(value, *, trusted_only=False, template_files=()):
    from jinja2 import Environment, TemplateSyntaxError, nodes

    from .runtime import (_FactKeyTemplate, _LateMacroLookupBinding, _UNRESOLVED_SELECTOR_KEY, _WHOLE_CONDITIONAL_TEMPLATE,
                          _selector_default_arguments, _selector_local_values, _selector_scope,
                          _setup_builtin_lookup, _template_file_options, _template_newline_sequence,
                          _template_task_only_args)

    if trusted_only:
        try:
            from ansible.template import is_trusted_as_template
        except ImportError:
            def is_trusted_as_template(value):
                return not getattr(value, "__UNSAFE__", False)

    env = Environment()
    names = {plugin: set() for plugin in _CONTROLLER_LOOKUP_TERMS}
    sources = {}

    def collect_first_terms(text):
        for plugin, term in _LEGACY_FIRST_LOOKUP.findall(text):
            if _CONTROLLER_LOOKUP_TERMS[plugin].fullmatch(term):
                names[plugin].add(term)

    def literal_scalar(node):
        if isinstance(node, nodes.Const) and isinstance(node.value, (str, int, float, type(None))):
            return node.value
        if (isinstance(node, (nodes.Neg, nodes.Pos)) and isinstance(node.node, nodes.Const)
                and type(node.node.value) in (int, float)):
            return -node.node.value if isinstance(node, nodes.Neg) else node.node.value
        return _UNRESOLVED_SELECTOR_KEY

    def bound_scalar(node, bindings):
        if isinstance(node, nodes.Name):
            sources = bindings.get(id(node), {}).get(node.name, ())
            return _selector_local_values({node.name: sources}, bindings)[node.name]
        return literal_scalar(node)

    def literal_default_fallback(node, bindings):
        trims = []
        while isinstance(node, nodes.Filter) and node.name == "trim":
            if node.dyn_args is not None or node.dyn_kwargs is not None or len(node.args) + len(node.kwargs) > 1:
                return None
            if node.kwargs and node.kwargs[0].key != "chars":
                return None
            args = node.args or [keyword.value for keyword in node.kwargs]
            chars = literal_scalar(args[0]) if args else None
            if chars is not None and not isinstance(chars, str):
                return None
            trims.append(chars)
            node = node.node
        if not isinstance(node, nodes.Filter) or node.name not in ("default", "d"):
            return None
        options = _selector_default_arguments(node)
        fallback = options.get("default_value") if options is not None else None
        if not isinstance(fallback, nodes.Const) or not _is_templated(fallback.value):
            return None

        primary = bound_scalar(node.node, bindings)
        if primary is not _UNRESOLVED_SELECTOR_KEY:
            boolean = bound_scalar(options["boolean"], bindings) if "boolean" in options else False
            if primary or (boolean is not _UNRESOLVED_SELECTOR_KEY and not boolean):
                return None
        text = fallback.value
        for chars in reversed(trims):
            text = text.strip(chars)
        return text if _is_templated(text) else None

    def literal_key(node):
        if isinstance(node, nodes.Tuple):
            members = tuple(literal_key(item) for item in node.items)
            if all(member is not _UNRESOLVED_SELECTOR_KEY for member in members):
                return members
            return _UNRESOLVED_SELECTOR_KEY
        return literal_scalar(node)

    def literal_concatenations(node, analysis, text_limit, macro_options, required):
        # Reuse the finite value walk for each operand. Join only complete
        # strings so runtime operands cannot change what counts as a template.
        cached = {}
        active = set()

        def expand(concat):
            if concat in cached:
                return cached[concat]
            if concat in active or len(active) >= 64:
                return ()
            active.add(concat)
            try:
                segments = []
                for part in concat.nodes:
                    choices = {}
                    for candidate, path in values((part,), analysis, trace=True, macro_options=macro_options,
                                                  required=required):
                        scalar = literal_scalar(candidate)
                        if scalar is not _UNRESOLVED_SELECTOR_KEY:
                            alternatives = ((str(scalar), frozenset()),)
                        elif isinstance(candidate, nodes.Concat):
                            alternatives = expand(candidate)
                        else:
                            continue
                        for text, decisions in alternatives:
                            merged = merge_projection_decisions(path, decisions)
                            if merged is not None:
                                choices[text, merged] = None
                                if len(choices) == 64:
                                    break
                        if len(choices) == 64:
                            break
                    if not choices:
                        cached[concat] = ()
                        return ()
                    segments.append(tuple(choices))
                cached[concat] = bounded_projections(segments, [], text_limit=text_limit)
                return cached[concat]
            finally:
                active.remove(concat)

        return expand(node)

    def values(inputs, analysis, *, containers=False, trace=False, macro_options=False, text_limit=None,
               required=frozenset(), expanded=()):
        """Yield syntactically finite values without invoking plugins or resolving runtime data."""
        bindings, unreachable, value_branches, guards = analysis
        empty = frozenset()
        pending = [(node, (), required) for node in inputs]
        pending.extend((node, (), path) for node, path in expanded)
        visited = {}
        while pending:
            node, members, decisions = pending.pop()
            late_option = macro_options and isinstance(node, _LateMacroLookupBinding)
            if (not isinstance(node, nodes.Node) and not late_option) or id(node) in unreachable:
                continue
            if trace and id(node) in guards:
                guard = guards[id(node)]
                decisions = merge_projection_decisions(decisions, guard) if guard is not None else None
                if decisions is None:
                    continue
            paths = visited.setdefault((id(node), members), set())
            # Repeated aliases can converge with many different branch histories.
            if decisions in paths or len(paths) >= 64:
                continue
            paths.add(decisions)
            if late_option:
                pending.extend((source, members, decisions) for source in node.sources)
            elif isinstance(node, nodes.Name):
                pending.extend((source, members, decisions)
                               for source in bindings.get(id(node), {}).get(node.name, ()))
            elif isinstance(node, nodes.CondExpr):
                for arm, chosen in ((node.expr1, True), (node.expr2, False)):
                    required = branch_decision(node.test, chosen, bindings) if trace else empty
                    selected = merge_projection_decisions(decisions, required)
                    if selected is not None:
                        pending.append((arm, members, selected))
            elif isinstance(node, (nodes.And, nodes.Or)):
                forced = value_branches.get(id(node))
                short_circuit = isinstance(node, nodes.Or)
                for arm, chosen in ((node.left, short_circuit), (node.right, not short_circuit)):
                    if forced is not None and arm is not forced:
                        continue
                    required = branch_decision(node.left, chosen, bindings) if trace else empty
                    selected = merge_projection_decisions(decisions, required)
                    if selected is not None:
                        pending.append((arm, members, selected))
            elif isinstance(node, nodes.Getitem):
                index = literal_key(node.arg)
                if index is not _UNRESOLVED_SELECTOR_KEY:
                    pending.append((node.node, (index, *members), decisions))
            elif isinstance(node, nodes.Getattr) and not hasattr({}, node.attr):
                # Jinja tries attributes before mapping keys for dotted access.
                # A real dict attribute such as keys() shadows the literal key.
                pending.append((node.node, (node.attr, *members), decisions))
            elif members:
                index, rest = members[0], members[1:]
                if isinstance(node, (nodes.List, nodes.Tuple)) and isinstance(index, int):
                    if -len(node.items) <= index < len(node.items):
                        pending.append((node.items[index], rest, decisions))
                elif isinstance(node, nodes.Dict):
                    for pair in reversed(node.items):
                        key = literal_key(pair.key)
                        if key is _UNRESOLVED_SELECTOR_KEY:
                            # A later computed key may replace the earlier entry.
                            break
                        if key == index:
                            pending.append((pair.value, rest, decisions))
                            break
            elif containers and isinstance(node, (nodes.List, nodes.Tuple)):
                pending.extend((item, (), decisions) for item in node.items)
            elif containers and isinstance(node, nodes.Dict):
                for pair in node.items:
                    pending.extend(((pair.key, (), decisions), (pair.value, (), decisions)))
            else:
                if text_limit is not None and isinstance(node, nodes.Concat):
                    for text, path in literal_concatenations(node, analysis, text_limit, macro_options, decisions):
                        result = nodes.Const(text)
                        yield (result, path) if trace else result
                else:
                    yield (node, decisions) if trace else node

    def merge_projection_decisions(first, second):
        if any((name, not value) in first for name, value in second):
            return None
        return first | second

    def branch_decision(test, value, bindings):
        if isinstance(test, nodes.Not):
            test, value = test.node, not value
        # An external variable keeps its value across occurrences in one
        # render. Locally bound names may be rebound between the tests.
        if isinstance(test, nodes.Name) and test.name not in bindings.get(id(test), {}):
            return frozenset(((test.name, value),))
        return frozenset()

    def lookup_guards(tree, bindings, unreachable, inherited):
        # Keep external conditions both for direct calls and for references to
        # assignments. Nested argument templates start in the enclosing context.
        empty = frozenset()
        guards = {}
        pending = [(tree, inherited)]
        while pending:
            node, decisions = pending.pop()
            if id(node) in unreachable:
                continue
            if decisions != empty:
                guards[id(node)] = decisions
            if isinstance(node, nodes.If) and decisions is not None:
                remaining = decisions
                for branch in (node, *node.elif_):
                    pending.append((branch.test, remaining))
                    chosen = (merge_projection_decisions(remaining, branch_decision(branch.test, True, bindings))
                              if remaining is not None else None)
                    pending.extend((child, chosen) for child in branch.body)
                    if remaining is not None:
                        remaining = merge_projection_decisions(remaining, branch_decision(branch.test, False, bindings))
                pending.extend((child, remaining) for child in node.else_)
            elif isinstance(node, nodes.CondExpr) and decisions is not None:
                pending.append((node.test, decisions))
                for child, chosen in ((node.expr1, True), (node.expr2, False)):
                    if child is not None:
                        guard = branch_decision(node.test, chosen, bindings)
                        pending.append((child, merge_projection_decisions(decisions, guard)))
            elif isinstance(node, (nodes.And, nodes.Or)) and decisions is not None:
                pending.append((node.left, decisions))
                guard = branch_decision(node.left, isinstance(node, nodes.And), bindings)
                pending.append((node.right, merge_projection_decisions(decisions, guard)))
            else:
                pending.extend((child, decisions) for child in node.iter_child_nodes())
        return guards

    def output_projections(body, analysis, unknown, combine, *, keep_spans=False):
        # Static output is inserted where the template emits it, so quoting and
        # escaping in the surrounding expression still determine its meaning.
        bindings, unreachable, _, _ = analysis
        segments = []
        empty = frozenset()

        def fragment(text):
            return (text,) if keep_spans else text

        def project(body):
            return output_projections(body, analysis, unknown, combine, keep_spans=keep_spans)

        def with_decisions(body, required):
            if required is not None:
                for text, decisions in project(body):
                    merged = merge_projection_decisions(required, decisions)
                    if merged is not None:
                        yield text, merged

        for statement in body:
            if id(statement) in unreachable:
                continue
            if isinstance(statement, nodes.Output):
                for part in statement.nodes:
                    if isinstance(part, nodes.TemplateData):
                        segments.append(((fragment(part.data), empty),))
                        continue
                    alternatives = {}
                    for value, decisions in values((part,), analysis, trace=True):
                        scalar = literal_scalar(value)
                        text = str(scalar) if isinstance(scalar, (bool, str, int, float)) else unknown
                        alternatives[fragment(text), decisions] = None
                    segments.append(tuple(alternatives) or ((fragment(unknown), empty),))
            elif isinstance(statement, nodes.If):
                alternatives = []
                remaining = empty
                for branch in (statement, *statement.elif_):
                    if remaining is None:
                        break
                    if id(branch) not in unreachable and (not branch.body or
                            any(id(child) not in unreachable for child in branch.body)):
                        required = merge_projection_decisions(remaining, branch_decision(branch.test, True, bindings))
                        alternatives.extend(with_decisions(branch.body, required))
                    if isinstance(branch.test, nodes.Const) and branch.test.value is True:
                        remaining = None
                    else:
                        remaining = merge_projection_decisions(remaining, branch_decision(branch.test, False, bindings))
                if not statement.else_ or any(id(child) not in unreachable for child in statement.else_):
                    alternatives.extend(with_decisions(statement.else_, remaining))
                segments.append(tuple(dict.fromkeys(alternatives)))
            elif isinstance(statement, nodes.For):
                alternatives = project(statement.body) + project(statement.else_)
                segments.append(tuple(dict.fromkeys(alternatives)))
            elif isinstance(statement, (nodes.With, nodes.Scope)):
                segments.append(project(statement.body))
            elif not isinstance(statement, (nodes.Assign, nodes.AssignBlock, nodes.Macro, nodes.Import, nodes.FromImport)):
                segments.append(((fragment(unknown), empty),))
        return combine(segments)

    def bounded_projections(segments, truncated, *, required=frozenset(), spread=False, text_limit=None,
                            keep_spans=False):
        # Limit viable prefixes at each step. Filtering a Cartesian product
        # after generation would still visit exponentially many conflicts.
        outputs = [((), required)] if keep_spans else [("", required)]
        for choices in segments:
            if spread:
                # Retry each retained prefix before saturation, varying the
                # chosen arm so early guards remain in the bounded sample.
                candidates = ((prefix, choices[(index + rank) % len(choices)])
                              for rank in range(len(choices)) for index, prefix in enumerate(outputs))
            else:
                candidates = product(outputs, choices)
            extended = {}
            for (prefix, decisions), (suffix, required) in candidates:
                if text_limit is not None and len(prefix) + len(suffix) > text_limit:
                    continue
                merged = merge_projection_decisions(decisions, required)
                if merged is not None:
                    extended[prefix + suffix, merged] = None
                    if len(extended) > 64:
                        truncated.append(True)
                        break
            outputs = list(extended)[:64]
        return outputs

    def representative_projections(segments):
        outputs = {}

        def complete(segments, decisions):
            # Apply forced choices first, including constraints in the suffix.
            for choices in segments:
                if len(choices) == 1:
                    decisions = merge_projection_decisions(decisions, choices[0][1])
                    if decisions is None:
                        return None
            parts = []
            for choices in segments:
                for text, required in choices:
                    merged = merge_projection_decisions(decisions, required)
                    if merged is not None:
                        parts.append(text)
                        decisions = merged
                        break
                else:
                    return None
            return tuple(chain.from_iterable(parts)), decisions

        boolean = r"(?:true|false|True|False)"
        conjunction = re.compile(rf"\s*(?:(?:{boolean}|\(\s*{boolean}\s*\))\s+and(?:\s+|$))*")
        false_guard = re.compile(r"\b(?:false|False)\b")

        def viable_conjunction(segments):
            # Keep fixed syntax intact. Of the arms that emit literal guards,
            # prefer the ones that leave the authored call reachable. The
            # parser still evaluates the entire resulting expression.
            result = []
            for choices in segments:
                if len(choices) == 1:
                    result.append(choices)
                elif all(conjunction.fullmatch("".join(spans)) for spans, _ in choices):
                    result.append(tuple(choice for choice in choices if not false_guard.search("".join(choice[0]))))
                else:
                    return None
            return result

        # Witness one compatible projection per authored call before spending
        # the sample budget on alternative prefixes. The normal parser still
        # decides whether the call is reachable in the complete expression.
        authored_seeds = [(index, choice) for index, choices in enumerate(segments)
                          for choice in choices if any(_LOOKUP_CALL_TEXT.search(span) for span in choice[0])]
        conjunctions = {}
        for index, seed in authored_seeds:
            prefix = segments[:index]
            if index not in conjunctions:
                conjunctions[index] = viable_conjunction(prefix)
            viable = conjunctions[index]
            choices = [*(prefix if viable is None else viable), (seed,), *segments[index + 1:]]
            projection = complete(choices, seed[1])
            if projection is not None:
                outputs[projection] = None
                if len(outputs) == 64:
                    return list(outputs)

        def prefix_projections(index, seed):
            text, required = seed
            prefixes = bounded_projections(segments[:index], [], required=required, spread=True, keep_spans=True)
            # A witness may be blocked by the fixed syntax. Give both ends
            # of the fallback sample a turn before other retries consume it.
            for rank in range(len(prefixes)):
                position = rank // 2 if rank % 2 == 0 else -1 - rank // 2
                prefix, decisions = prefixes[position]
                tail = complete(segments[index + 1:], decisions)
                if tail is not None:
                    suffix, selected = tail
                    yield prefix + text + suffix, selected

        retries = deque(prefix_projections(index, seed) for index, seed in authored_seeds[:64])
        while retries:
            retry = retries.popleft()
            projection = next(retry, None)
            if projection is not None:
                outputs[projection] = None
                if len(outputs) == 64:
                    return list(outputs)
                retries.append(retry)

        seeds = [(-1, ((), frozenset()))]
        seeds.extend((index, choice) for index, choices in enumerate(segments) if len(choices) > 1
                     for choice in choices)
        for index, seed in seeds:
            choices = segments if index < 0 else [*segments[:index], (seed,), *segments[index + 1:]]
            projection = complete(choices, seed[1])
            if projection is not None:
                outputs[projection] = None
                if len(outputs) == 64:
                    break
        return list(outputs)

    def projected_first_terms(source, unknown):
        # An interpolation can supply an operator or other syntax. Use the
        # lexer even when the projected expression does not parse, so string
        # contents cannot turn into executable lookup calls.
        try:
            tokens = [(kind, value) for _, kind, value in env.lex(source) if kind != "whitespace"]
        except TemplateSyntaxError:
            return
        for index in range(len(tokens) - 4):
            head = tokens[index:index + 5]
            if (head[0] == ("name", "lookup") and head[1] == ("operator", "(")
                    and (index == 0 or tokens[index - 1] != ("operator", "."))
                    and head[2][0] == "string" and head[3] == ("operator", ",") and head[4][0] == "string"):
                match = _LEGACY_FIRST_LOOKUP.fullmatch("".join(value for _, value in head))
                if match:
                    plugin, term = match.groups()
                    if unknown not in term and _CONTROLLER_LOOKUP_TERMS[plugin].fullmatch(term):
                        yield plugin, term

    def mark_authored_lookup_calls(spans):
        # Lex the complete expression so surrounding quotes and parentheses
        # remain balanced. Admit a call only when one span supplies it in full.
        source = "{{ " + "".join(spans) + " }}"
        # Jinja lexes normalized newlines. Keep span endpoints in the same
        # coordinates, including a CRLF split across two emitted spans.
        discarded = [match.start() + 1 for match in re.finditer(r"\r\n", source)]
        boundaries = tuple(offset - bisect_left(discarded, offset)
                           for offset in accumulate(map(len, spans), initial=3))
        source = source.replace("\r\n", "\n").replace("\r", "\n")
        tokens = []
        offset = 0
        try:
            for _, kind, value in env.lex(source):
                if not source.startswith(value, offset):
                    return None
                if kind != "whitespace":
                    tokens.append((offset, kind, value))
                offset += len(value)
        except TemplateSyntaxError:
            return None

        openings = []
        grouped_names = {}
        targets = set()
        for end, (offset, kind, value) in enumerate(tokens):
            if (kind, value) == ("operator", "("):
                openings.append(end)
            if (kind, value) != ("operator", ")") or not openings:
                continue
            opening = openings.pop()
            if end == opening + 2 and tokens[opening + 1][1] == "name":
                grouped_names[end] = opening, opening + 1
            elif end - 1 in grouped_names and grouped_names[end - 1][0] == opening + 1:
                grouped_names[end] = opening, grouped_names[end - 1][1]
            start, target = grouped_names.get(opening - 1, (opening - 1, opening - 1))
            if start < 1:
                continue
            name_offset, name_kind, name = tokens[target]
            if (name_kind != "name" or name not in ("lookup", "query", "q")
                    or tokens[start - 1][1:] == ("operator", ".")):
                continue
            boundary = bisect_right(boundaries, tokens[start][0])
            if boundary < len(boundaries) and offset + 1 <= boundaries[boundary]:
                targets.add(name_offset)
        if not targets:
            return None

        # Distinguish authorized call nodes by occurrence. Restore the names
        # before analyzing scopes, so lexical shadowing applies as usual.
        prefix = "__ansiroll_authored_"
        while prefix in source:
            prefix += "_"
        parts = []
        begin = 0
        for offset in sorted(targets):
            parts.extend((source[begin:offset], prefix))
            begin = offset
        return "".join((*parts, source[begin:])), prefix

    def expanded_option_values(mapping, bindings):
        # A computed key can leave an earlier option intact. Remove only
        # values known to have a later write to the same key.
        seen = set()
        options = []
        for pair in reversed(mapping.items):
            key = literal_key(pair.key)
            if key is _UNRESOLVED_SELECTOR_KEY:
                key = bound_scalar(pair.key, bindings)
            if key is _UNRESOLVED_SELECTOR_KEY:
                options.append(pair.value)
            elif not isinstance(key, str):
                return ()
            elif key not in seen:
                seen.add(key)
                options.append(pair.value)
        return reversed(options)

    @lru_cache(maxsize=64)
    def parse_guard_projection(source, parser):
        tree = parser.parse(source)
        # Jinja joins adjacent literals before analysis. Keep incoming
        # guards intact when another template or expression can be emitted.
        if any(_is_templated(literal.value) for literal in tree.find_all(nodes.Const)):
            return tree, None
        if any(_LOOKUP_CALL_TEXT.search(part.data) for part in tree.find_all(nodes.TemplateData)):
            return tree, None
        return tree, frozenset(name.name for name in tree.find_all(nodes.Name))

    analysis_errors = (AssertionError, TemplateSyntaxError, RecursionError, SyntaxError, TypeError, ValueError, re.error)

    def collect(text, environment, *, evaluate_output=False):
        indirect = evaluate_output is _LookupIndirectAssertion
        if evaluate_output and not _is_templated(text):
            text, evaluate_output = "{{ " + text + " }}", False
        empty = frozenset()
        # Additional exact guard contexts may be needed after the usual
        # projection budget. Bound the fallback by the authored input size.
        guard_budget = max(64, len(text))
        guard_visits = {}
        templates = [(text, environment, evaluate_output, indirect, None, empty)]
        while templates:
            queued = templates.pop()
            source, parser, evaluate_output, first_term_only, projection, inherited = queued
            projected_unknown, lexical_fallback, authored_prefix = projection or (None, False, None)
            if not _LOOKUP_CALL_TEXT.search(source):
                continue
            tree = None
            # Recursive syntax, projection and escapes can assemble names.
            # Restrict projection to templates whose parsed names are final.
            if (inherited and not evaluate_output and projection is None
                    and not any(part in source for part in ("~", "\\", "{%", "{#"))):
                try:
                    tree, relevant = parse_guard_projection(source, parser)
                except analysis_errors:
                    continue
                if relevant is not None:
                    inherited = frozenset((name, value) for name, value in inherited if name in relevant)
            source_key = queued[:-1]
            paths = sources.setdefault(source_key, set())
            if inherited in paths or empty in paths or any(path < inherited for path in paths):
                continue
            if inherited:
                paths.difference_update([path for path in paths if inherited < path])
                visits = guard_visits.get(source_key, 0)
                if visits >= guard_budget:
                    raise ValueError("controller lookup capture exceeded the guard analysis limit")
                guard_visits[source_key] = visits + 1
            else:
                paths.clear()
            paths.add(inherited)
            try:
                if tree is None:
                    tree = parser.parse(source)
                if projected_unknown:
                    # An unknown emitted fragment can land inside a quoted
                    # string. Keep that literal unknown while folding tests
                    # that are independent of the fragment.
                    for literal in tree.find_all(nodes.Const):
                        if isinstance(literal.value, str) and projected_unknown in literal.value:
                            literal.value = _UNRESOLVED_SELECTOR_KEY
                allowed_calls = None
                if authored_prefix:
                    allowed_calls = set()
                    for call in tree.find_all(nodes.Call):
                        target = call.node
                        if isinstance(target, nodes.Name) and target.name.startswith(authored_prefix):
                            allowed_calls.add(id(call))
                    for name in tree.find_all(nodes.Name):
                        if name.name.startswith(authored_prefix):
                            name.name = name.name[len(authored_prefix):]
                value_branches = {}
                bindings, unreachable, calls, _, _ = _selector_scope(
                    tree, {}, retain_mutable=True, lookup_inputs=True, value_branches=value_branches)
                guards = lookup_guards(tree, bindings, unreachable, inherited)
                analysis = bindings, unreachable, value_branches, guards
            except analysis_errors:
                if lexical_fallback:
                    # Interpolation may supply syntax rather than a value.
                    for plugin, term in projected_first_terms(source, projected_unknown):
                        names[plugin].add(term)
                continue
            if parser is env and not projected_unknown:
                output = [part for node in tree.body if isinstance(node, nodes.Output) for part in node.nodes]
                unknown = "__ansiroll_expr"
                while unknown in source:
                    unknown += "_"
                if evaluate_output:
                    condition = issubclass(evaluate_output, _LookupCondition)
                    if not condition or not _WHOLE_CONDITIONAL_TEMPLATE.match(source):
                        truncated = []
                        outputs = output_projections(
                            tree.body, analysis, unknown,
                            lambda segments: bounded_projections(segments, truncated, required=inherited))
                        templates.extend(("{{ " + expression + " }}", env, False, first_term_only,
                                          (unknown, True, None), path) for expression, path in outputs)
                        if truncated:
                            representatives = output_projections(
                                tree.body, analysis, unknown, representative_projections, keep_spans=True)
                            for spans, path in representatives:
                                path = merge_projection_decisions(inherited, path)
                                marked = mark_authored_lookup_calls(spans) if path is not None else None
                                if marked is not None:
                                    expression, prefix = marked
                                    templates.append((expression, env, False, first_term_only,
                                                      (unknown, False, prefix), path))
                    # A whole expression may return an indirect list of
                    # conditions. A list embedded in text is just rendered text.
                    accepts_list = issubclass(evaluate_output, _LookupAssertion) or (
                        condition and _core_version() < (2, 19))
                    if accepts_list and len(tree.body) == 1 and len(output) == 1:
                        for part in values(output, analysis):
                            if isinstance(part, (nodes.List, nodes.Tuple)):
                                for item in values(part.items, analysis, containers=True):
                                    if isinstance(item, nodes.Const) and isinstance(item.value, str):
                                        templates.append((item.value, env, evaluate_output, first_term_only, None, inherited))
                elif (all(isinstance(node, (nodes.Output, nodes.Assign, nodes.AssignBlock)) for node in tree.body)
                      and any(isinstance(part, nodes.TemplateData) and _LOOKUP_CALL_TEXT.search(part.data)
                              for part in output)):
                    # Keep the authored expression text. The generated segments
                    # are unknown and cannot provide additional lookup terms.
                    projected = "".join(part.data if isinstance(part, nodes.TemplateData) else unknown
                                        for part in output)
                    templates.append(("{{ " + projected + " }}", env, False, True, (unknown, False, None), inherited))
            for call in calls:
                target = call.node
                if not isinstance(target, nodes.Name) or target.name not in ("lookup", "query", "q"):
                    continue
                local = bindings.get(id(target), {}).get(target.name, (None,))
                rebound = None not in local
                if rebound and (target.name != "lookup" or all(
                        isinstance(binding, (nodes.Const, nodes.List, nodes.Tuple, nodes.Dict)) for binding in local)):
                    continue
                if first_term_only and target.name != "lookup":
                    continue
                required = guards.get(id(call), inherited)
                if required is None or (allowed_calls is not None and id(call) not in allowed_calls):
                    continue
                positional = call.args[1:]
                expanded_args = []
                starred_plugins = []
                if call.dyn_args is not None:
                    for expansion, path in values((call.dyn_args,), analysis, trace=True, required=required):
                        if isinstance(expansion, (nodes.List, nodes.Tuple)) and expansion.items:
                            terms = expansion.items
                            if not call.args:
                                plugin, *terms = terms
                                if (first_term_only or rebound or not isinstance(plugin, nodes.Const)
                                        or not isinstance(plugin.value, str)):
                                    continue
                                starred_plugins.append((plugin, terms, (), path))
                            expanded_args.extend((item, path) for item in terms)
                # The runtime templates string terms and options in the same
                # context before dispatch. Bind expansion members to their arm.
                inputs = [*positional, *(keyword.value for keyword in call.kwargs)]
                expanded_options = []
                if call.dyn_kwargs is not None:
                    for expansion, path in values((call.dyn_kwargs,), analysis, macro_options=True,
                                                  trace=True, required=required):
                        if isinstance(expansion, nodes.Dict):
                            expanded_options.extend((value, path)
                                                    for value in expanded_option_values(expansion, bindings))
                # Bound synthesized text and alternatives when aliases repeat
                # an operand. A shadowed callable may render in another scope.
                same_context = all(binding is None for binding in local)
                for arg, path in values(inputs, analysis, containers=True, trace=True, macro_options=True,
                                        text_limit=64 * len(source), required=required,
                                        expanded=(*expanded_args, *expanded_options)):
                    nested_path = path if same_context else empty
                    if isinstance(arg, nodes.Const) and _is_templated(arg.value):
                        templates.append((arg.value, env, False, first_term_only or rebound, None, nested_path))
                    else:
                        fallback = literal_default_fallback(arg, bindings)
                        if fallback is not None:
                            templates.append((fallback, env, False, True, None, nested_path))
                if first_term_only or rebound:
                    positional, expanded_args, starred_plugins = positional[:1], (), []
                argument_groups = ([(call.args[0], positional, expanded_args, required)]
                                   if call.args else starred_plugins)
                for plugin_node, args, expanded_terms, guard in argument_groups:
                    if not isinstance(plugin_node, nodes.Const) or not isinstance(plugin_node.value, str):
                        continue
                    plugin = _setup_builtin_lookup(plugin_node.value)
                    if plugin not in names:
                        continue
                    pattern = _CONTROLLER_LOOKUP_TERMS[plugin]
                    terms = values(args, analysis, trace=True, required=guard, expanded=expanded_terms)
                    names[plugin].update(arg.value for arg, _ in terms
                                         if isinstance(arg, nodes.Const) and isinstance(arg.value, str)
                                         and pattern.fullmatch(arg.value))

    seen = set()
    pending = [value]
    while pending:
        item = pending.pop()
        if isinstance(item, str):
            if not trusted_only or is_trusted_as_template(item):
                if isinstance(item, _LookupExpression):
                    collect(item, env, evaluate_output=type(item))
                elif _is_templated(item):
                    collect(item, env)
                else:
                    # Some plain strings become expressions only at runtime,
                    # such as conditions supplied through an assert args mapping.
                    collect_first_terms(item)
        elif isinstance(item, (dict, list, tuple)) and id(item) not in seen:
            seen.add(id(item))
            if isinstance(item, dict):
                if item.keys() not in ({"__ansiroll_unsafe__"}, {"__ansiroll_vault__"},
                                       {"__ansiroll_untrusted_condition__"}):
                    pending.extend(item.values())
                    # Explicitly templated fact keys also appear as sources in
                    # set_fact_key_templates. Other keys are normally data.
                    for key in item:
                        if (isinstance(key, _FactKeyTemplate)
                                or trusted_only and _is_templated(key) and is_trusted_as_template(key)):
                            collect_first_terms(key)
            else:
                pending.extend(item)

    template_options = set(_template_task_only_args()) - {"output_encoding"}
    for source, args, unresolved in template_files:
        if not _LOOKUP_CALL_TEXT.search(source):
            continue
        options = {key: args[key] for key in template_options & args.keys()}
        literals = {key: value["__ansiroll_unsafe__"] for key, value in options.items()
                    if isinstance(value, dict) and value.keys() == {"__ansiroll_unsafe__"}}
        dynamic = any(_contains_dynamic_value(value) for key, value in options.items() if key not in literals)
        if unresolved or dynamic or {"_raw_params", "_variable_params"} & args.keys():
            # Preserve the previous single-term behavior where the source or
            # its delimiters are only resolved at launch.
            collect_first_terms(source)
            continue
        options.update(literals)
        try:
            body, settings, _ = _template_file_options(source, options, lambda _: None)
            newline = _template_newline_sequence(options)
            if newline not in ("\n", "\r", "\r\n"):
                continue
            parser = env.overlay()
            settings = {"newline_sequence": newline, "keep_trailing_newline": False, **dict(settings)}
            for key, value in settings.items():
                setattr(parser, key, value)
        except (AssertionError, SyntaxError, TypeError, ValueError):
            # Invalid options are reported by the template task if it runs.
            continue
        collect(body, parser)
    return names


def _controller_config_values(names):
    from ansible import constants as C

    values = {}
    for name in sorted(names):
        try:
            values[name] = C.config.get_config_value(name)
        except Exception:
            # Config keys differ across core releases.
            pass
    return values


def _fact_schema():
    """Fact shape emitted by the ansible-core version doing the compilation."""
    try:
        from ansible.release import __version__
        match = re.match(r"^(\d+)\.(\d+)", __version__)
        if match:
            return "%s.%s" % match.groups()
    except Exception:
        pass
    return "2.10"


def _resolved_play_vars(play, all_vars, basedir, unresolved=None, ordered=None, order_deferred=None, hash_scope=None):
    """Merge static vars_files at their play-var precedence.

    Templated names are rendered like Ansible does, with play vars and extra vars. Names that stay unknown are
    appended to ``unresolved``.
    """
    from ansible import constants as C
    from ansible.errors import AnsibleFileNotFound
    from ansible.utils.vars import combine_vars

    out = dict(play.vars or {})
    use_search_stack = _core_version() >= (2, 12)
    compile_extra_vars = {}
    selector_magic = {}
    role_defaults = {}
    if ordered is not None:
        manager = play.get_variable_manager()
        compile_extra_vars = manager.extra_vars
        extra_replacements = {key for key, value in compile_extra_vars.items()
                              if C.DEFAULT_HASH_BEHAVIOUR != "merge" or not isinstance(value, dict)}
        role_defaults = _gather_role_defaults(_gather_public_roles(play))
        selector_magic = _gather_selector_magic(play)
    if hash_scope is not None:
        hash_scope.update(combine_vars(role_defaults, out))
    bundled_inputs = set()
    scanned = 0
    for entry in _as_list(getattr(play, "vars_files", None)):
        defer_for_order = False
        selected = {}
        checked_paths = {}
        controller_candidates = {}
        for filename in _as_list(entry):
            if not isinstance(filename, str):
                continue
            raw = filename
            filename = _PLAYBOOK_DIR_RE.sub(lambda _m: basedir, filename)
            candidate_source = filename
            controller_inputs = None
            if _is_templated(filename):
                # A deferred file may change a later selector's inputs.
                if ordered is not None:
                    from .runtime import _GATHER_STRING_METHODS

                    selector_vars = hash_scope if hash_scope is not None else {**role_defaults, **out}
                    inputs = combine_vars(combine_vars(selector_vars, compile_extra_vars), selector_magic)
                    portable = _gather_timeout_dependencies(filename, inputs, _GATHER_STRING_METHODS, selector=True)
                    requires_controller, required_plugins = _vars_filename_controller_requirements(filename, portable)
                    # A templated leading directory cannot be bundled by the
                    # filename glob. Keep its known choice unless order requires replay.
                    if portable is not None and not _vars_file_has_dynamic_directory(filename):
                        defer_for_order |= bool(portable[1] - extra_replacements - selector_magic.keys())
                    dependencies = portable
                    paths, unknown_lookup = set(), set()
                    if portable is None or requires_controller:
                        dependencies = _gather_timeout_dependencies(
                            filename, inputs, _GATHER_STRING_METHODS, selector=True, allow_controller=True,
                            paths=paths, unknown_lookup=unknown_lookup)
                        if dependencies is not None and not unknown_lookup:
                            controller_inputs = {"inputs": dependencies[0], "paths": sorted(paths, key=repr)}
                            if requires_controller:
                                controller_inputs["controller_only"] = True
                            if required_plugins:
                                controller_inputs["jinja_plugins"] = required_plugins
                    if unresolved and dependencies is not None:
                        earlier = _deferred_vars_files(play, basedir, unresolved[scanned:])
                        for index, previous in enumerate(earlier, start=scanned):
                            if order_deferred and index in order_deferred:
                                previous["files"].update(order_deferred[index][0])
                            for contents in previous["files"].values():
                                if isinstance(contents, list):
                                    for mapping in contents:
                                        bundled_inputs.update(mapping)
                        scanned = len(unresolved)
                        selector_names = dependencies[1] | (bundled_inputs if unknown_lookup else set())
                        mutable_names = selector_names - extra_replacements - selector_magic.keys()
                        affected = mutable_names & bundled_inputs
                        defer_for_order |= bool(affected)
                        if unknown_lookup and affected:
                            scope = dict(dependencies[0])
                            scope.update({key: _tag_untrusted(inputs[key], template_syntax_only=True)
                                          for key in affected if key in inputs})
                            paths.update((key, ()) for key in affected)
                            controller_inputs = {"inputs": scope, "paths": sorted(paths, key=repr),
                                                 "controller_only": requires_controller}
                            if required_plugins:
                                controller_inputs["jinja_plugins"] = required_plugins
                # Template the playbook's own string: it keeps the trust tag that a substituted copy loses.
                selector_vars = dict(hash_scope if hash_scope is not None else {**role_defaults, **out},
                                     playbook_dir=basedir)
                filename = _template_vars_file_name(play, raw, selector_vars, all_vars, selector_magic)
                if filename is None:
                    if unresolved is not None and not defer_for_order:
                        if ordered is not None:
                            ordered.append(len(unresolved))
                        unresolved.append(entry)
                    break
            if ordered is not None:
                checked_paths[filename] = None
                if controller_inputs is not None:
                    controller_candidates[candidate_source] = dict(controller_inputs, name=filename)
            try:
                # 2.10 and 2.11 load relative to the playbook directory.
                path = filename
                if use_search_stack:
                    path = play._loader.path_dwim_relative_stack(
                        play.get_search_path(), "vars", filename)
                loaded = _load_vars_file(play, path)
            except AnsibleFileNotFound:
                # Like Ansible: only a missing file moves on to the next candidate.
                continue
            mappings = [item for item in _as_list(loaded) if isinstance(item, dict)]
            for item in mappings:
                out = combine_vars(out, item)
                if hash_scope is not None:
                    hash_scope.update(combine_vars(hash_scope, item))
            if defer_for_order:
                selected_path = os.path.normpath(play._loader.path_dwim(path))
                checked_paths[filename] = selected_path
                selected[selected_path] = _tag_untrusted(mappings)
            elif ordered is not None:
                ordered.append(_tag_untrusted(mappings))
            break
        if defer_for_order:
            if order_deferred is not None:
                order_deferred[len(unresolved)] = (selected, checked_paths, controller_candidates)
            ordered.append(len(unresolved))
            unresolved.append(entry)
    # The variable manager has already applied extra vars and any parser-level
    # transformations. Restrict it to actual play/vars-file keys so magic vars
    # and unrelated inventory state are not baked into every play.
    if all_vars:
        for key in list(out):
            if key in all_vars:
                out[key] = all_vars[key]
        # These lists are synthesized by ansible-core's variable manager rather
        # than stored in play.vars. Role tasks consume them like normal magic
        # variables, so preserve the controller's authoritative values.
        for key in (
            "role_names",
            "ansible_play_role_names",
            "ansible_role_names",
            "ansible_dependent_role_names",
        ):
            if key in all_vars:
                out[key] = all_vars[key]
    return out


@lru_cache(maxsize=1)
def _vars_filename_template_environment():
    from .runtime import _Templater

    return _Templater().env


def _vars_filename_controller_requirements(source, portable, *, paths=None, jinja_plugin_allowed=None):
    from jinja2 import nodes, TemplateSyntaxError
    from .runtime import _selector_template_sources

    env = _vars_filename_template_environment()
    values = portable[0] if portable is not None else {}
    bindings = ((name, ()) for name in values) if paths is None else paths
    sources = [source, *(alias for name, path in bindings
                         for alias, _, _ in _selector_template_sources(values.get(name), path))]
    missing_filters = set()
    missing_tests = set()
    for candidate in sources:
        try:
            parsed = env.parse(candidate)
        except TemplateSyntaxError:
            return True, {}
        for kind, node_type, supported, missing in (
                ("filter", nodes.Filter, env.filters, missing_filters),
                ("test", nodes.Test, env.tests, missing_tests)):
            for node in parsed.find_all(node_type):
                if jinja_plugin_allowed is not None and not jinja_plugin_allowed(kind, node.name):
                    return True, {}
                if node.name not in supported:
                    missing.add(node.name)
        for call in parsed.find_all(nodes.Call):
            if (isinstance(call.node, nodes.Name) and call.node.name in ("lookup", "query", "q")
                    and call.args and isinstance(call.args[0], nodes.Const)
                    and str(call.args[0].value).rsplit(".", 1)[-1] in ("file", "pipe")):
                return True, {}
    required = {kind: sorted(names) for kind, names in (("filters", missing_filters), ("tests", missing_tests)) if names}
    return bool(required), required


def _load_vars_file(play, path):
    try:
        return play._loader.load_from_file(path, trusted_as_template=True)
    except TypeError:
        return play._loader.load_from_file(path)


def _vars_file_glob_pattern(name):
    import glob

    return "*".join(glob.escape(part) for part in re.split(r"{{.*?}}|{%.*?%}", name, flags=re.S))


def _vars_file_has_dynamic_directory(name):
    return name.startswith(("{{", "{%")) and any(
        os.path.sep in literal for literal in re.split(r"{{.*?}}|{%.*?%}", name, flags=re.S))


def _finite_vars_file_names(source):
    """Return closed literal alternatives of inline conditional file names."""
    from jinja2 import Environment, TemplateSyntaxError, nodes

    def choices(node):
        if isinstance(node, nodes.TemplateData):
            return [node.data]
        if isinstance(node, nodes.Const) and isinstance(node.value, str):
            return [node.value]
        if isinstance(node, nodes.CondExpr):
            if isinstance(node.test, nodes.Const):
                return choices(node.expr1 if node.test.value else node.expr2)
            result = choices(node.expr1) + choices(node.expr2)
            if len(result) <= 128:
                return result
        if isinstance(node, (nodes.Template, nodes.Output, nodes.Concat)):
            parts = node.body if isinstance(node, nodes.Template) else node.nodes
            paths = [""]
            for part in parts:
                suffixes = choices(part)
                if len(paths) * len(suffixes) > 128:
                    break
                paths = [head + tail for head in paths for tail in suffixes]
            else:
                return paths
        raise ValueError("nonliteral vars file selector")

    try:
        return dict.fromkeys(choices(Environment(keep_trailing_newline=True).parse(source)))
    except (TemplateSyntaxError, ValueError):
        return None


def _deferred_vars_files(play, basedir, entries):
    """Bundle every file a vars_files entry left to the runtime could select, keyed by path.

    A templated name matches files by turning each template into a glob ``*``, so it cannot select a file
    in another directory level than the template's position. A name whose leading directory is a template
    can render to any directory, so its entry lists it under ``unmodeled``. A file the runtime must not load is bundled
    as an error marker that aborts the run if it is selected.
    """
    import glob
    from ansible.errors import AnsibleFileNotFound
    from .runtime import _vars_file_glob_covers

    if tuple(map(int, _fact_schema().split("."))) >= (2, 12):
        dirs, subdir = list(play.get_search_path()) + [basedir], "vars"
    else:
        dirs, subdir = [basedir], None
    dirs = [os.path.normpath(d) for d in dirs]
    deferred = []
    for entry in entries:
        names = [re.sub(r"{{\s*playbook_dir\s*}}", basedir, name) for name in _as_list(entry) if isinstance(name, str)]
        files = {}
        checked_paths = {}
        unmodeled = []
        for position, name in enumerate(names):
            if _vars_file_has_dynamic_directory(name):
                unmodeled.append(name)
                continue
            if not _is_templated(name):
                try:
                    path = (play._loader.path_dwim_relative_stack(play.get_search_path(), subdir, name)
                            if subdir else play._loader.path_dwim(name))
                except AnsibleFileNotFound:
                    continue
                if not os.path.exists(path):
                    continue
                path = os.path.normpath(path)
                checked_paths[name] = path
                if path not in files:
                    files[path] = _bundled_vars_file(play, path)
                # A literal match succeeds or raises a read error before
                # Ansible can consider any remaining first-found candidates.
                names = names[:position + 1]
                break
            pattern = _vars_file_glob_pattern(os.path.expanduser(name))
            finite_names = _finite_vars_file_names(name) if _is_templated(name) else None
            variants = ([(expanded, glob.escape(expanded)) for candidate in finite_names
                         if os.pardir not in candidate.split(os.path.sep)
                         and _vars_file_glob_covers(pattern, expanded := os.path.expanduser(candidate))]
                        if finite_names else [(name, pattern)])
            patterns = []
            for candidate, variant in variants:
                if os.path.isabs(os.path.expanduser(candidate)):
                    patterns.append(variant)
                    continue
                for d in dirs:
                    if subdir and (_core_version() < (2, 21) or candidate.split("/")[0] != subdir):
                        patterns.append(os.path.join(glob.escape(d), subdir, variant))
                    patterns.append(os.path.join(glob.escape(d), variant))
            for path in patterns:
                for found in glob.glob(path):
                    found = os.path.normpath(found)
                    if found not in files and (os.path.isfile(found) or os.path.isdir(found)):
                        files[found] = _bundled_vars_file(play, found)
        entry = {"names": names, "dirs": dirs, "subdir": subdir, "files": files}
        if checked_paths:
            entry["checked_paths"] = checked_paths
        if any(name.startswith("~/") for name in names):
            entry["controller_home"] = os.path.expanduser("~")
        if unmodeled:
            entry["unmodeled"] = unmodeled
        deferred.append(entry)
    return deferred


def _bundled_vars_file(play, path):
    """A candidate's vars, or an error marker: the glob also matches playbooks, task files and secrets."""
    from ansible.errors import AnsibleParserError

    if not os.path.isfile(path):
        return {"__ansiroll_vars_file_error__": "Invalid vars_files file %r: expected a regular file" % path, "rc": 1}
    try:
        loaded = _load_plain_ansible_source(play._loader.path_dwim(path))
        if isinstance(loaded, dict) or loaded is None:
            return _tag_untrusted([loaded] if loaded else [])
        from ansible.vars.manager import preprocess_vars
        return _tag_untrusted(preprocess_vars(loaded))
    except _UnbundledVaultFile:
        return {"__ansiroll_vars_file_error__": "ansiroll: vars file %r holds vault-encrypted data, so it was not "
                "bundled for a name only known at run time; make the vars_files name resolvable at compile time"
                % path}
    except Exception as ex:
        return {"__ansiroll_vars_file_error__": "Invalid vars_files file %r: %s" % (path, ex),
                "rc": 4 if isinstance(ex, AnsibleParserError) else 1}


class _UnbundledVaultFile(ValueError):
    pass


def _load_plain_ansible_source(path, *, opener=None):
    """Parse one validated snapshot of a source that must be unencrypted."""
    from ansible.module_utils.common.text.converters import to_text
    from ansible.parsing.dataloader import DataLoader

    source_opener = opener or _open_role_source
    with open(path, "rb", opener=lambda name, _: source_opener(name)) as fh:
        if not stat.S_ISREG(os.fstat(fh.fileno()).st_mode):
            raise ValueError("expected a regular file")
        data = to_text(fh.read(), errors="surrogate_or_strict")
    if _ansible_source_contains_vault(data):
        raise _UnbundledVaultFile(path)
    try:
        from ansible._internal._datatag._tags import TrustedAsTemplate
    except ImportError:
        pass
    else:
        data = TrustedAsTemplate().tag(data)
    return DataLoader().load(data, file_name=path, show_content=False)


def _ansible_source_contains_vault(data):
    from ansible.parsing.vault import is_encrypted

    if is_encrypted(data):
        return True
    if data.lstrip().startswith(("{", "[")):
        import json
        try:
            from ansible._internal._json._profiles._legacy import Decoder
            from ansible.parsing.vault import EncryptedString
        except ImportError:
            from ansible.parsing.ajson import AnsibleJSONDecoder as Decoder
            from ansible.parsing.yaml.objects import AnsibleVaultEncryptedUnicode as EncryptedString
        try:
            decoded = json.loads(data, cls=Decoder)
        except Exception:
            # Ansible retries the whole document as YAML if JSON decoding fails.
            pass
        else:
            pending = [decoded]
            while pending:
                value = pending.pop()
                if isinstance(value, EncryptedString):
                    return True
                if isinstance(value, dict):
                    pending.extend(value.values())
                elif isinstance(value, list):
                    pending.extend(value)
            return False
    if "!" not in data:
        return False
    import yaml

    try:
        # Inspect tags before constructing values. A Vault value used as a
        # mapping key may be decrypted by the YAML constructor itself.
        return any(
            event.tag in ("!vault", "!vault-encrypted")
            for event in yaml.parse(data, Loader=getattr(yaml, "CSafeLoader", yaml.SafeLoader))
            if isinstance(event, yaml.ScalarEvent)
        )
    except (yaml.YAMLError, UnicodeError, RecursionError):
        # The Ansible loader supplies the diagnostic for malformed input.
        return False


def _template_vars_file_name(play, filename, play_vars, all_vars, magic_vars):
    from ansible.utils.vars import combine_vars

    variables = combine_vars(play_vars, all_vars or {})
    variables = combine_vars(variables, play.get_variable_manager().extra_vars)
    variables = combine_vars(variables, magic_vars)
    try:
        from ansible.template import Templar
        try:
            templar = Templar(loader=play._loader, variables=variables)
        except TypeError:
            templar = Templar(loader=play._loader)
            templar.available_variables = variables
        rendered = templar.template(filename, fail_on_undefined=True)
    except Exception:
        return None
    if not isinstance(rendered, str) or _is_templated(rendered):
        return None
    return rendered


def _tag_untrusted(value, template_syntax_only=False, preserve_vault=False, *, tag_values=True, native_text_type=None):
    """Mark untrusted values and preserve authored template keys in mappings."""
    from .runtime import _FactKeyTemplate

    try:
        from ansible._internal._datatag._tags import TrustedAsTemplate
    except ImportError:
        def untrusted(v):
            return getattr(v, "__UNSAFE__", False)
    else:
        def untrusted(v):
            return not TrustedAsTemplate.is_tagged_on(v)

    encrypted = unavailable = ()
    legacy_vault = False
    if preserve_vault:
        try:
            from ansible._internal._templating._jinja_common import VaultExceptionMarker
            from ansible.parsing.vault import EncryptedString
        except ImportError:
            from ansible.parsing.yaml.objects import AnsibleVaultEncryptedUnicode

            encrypted = (AnsibleVaultEncryptedUnicode,)
            legacy_vault = True
        else:
            encrypted = (EncryptedString,)
            unavailable = (VaultExceptionMarker,)

    def walk(v):
        if native_text_type is not None and isinstance(v, native_text_type):
            return v
        if isinstance(v, unavailable):
            return {"__ansiroll_vault__": None}
        if isinstance(v, encrypted):
            if legacy_vault and v.vault is None:
                return {"__ansiroll_vault__": None}
            try:
                plaintext = str(v)
            except Exception:
                # Only an error marker needs to cross to the execution host.
                return {"__ansiroll_vault__": None}
            if legacy_vault and tag_values and untrusted(v):
                if not template_syntax_only or any(token in plaintext for token in ("{{", "{%", "{#")):
                    return {"__ansiroll_unsafe__": plaintext}
            return walk(plaintext)
        if tag_values and isinstance(v, str) and untrusted(v):
            if not template_syntax_only or "{{" in v or "{%" in v or "{#" in v:
                return {"__ansiroll_unsafe__": str(v)}
        if isinstance(v, dict):
            return {_FactKeyTemplate(k) if isinstance(k, str) and ("{{" in k or "{%" in k)
                    and (native_text_type is None or not isinstance(k, native_text_type))
                    and not untrusted(k) else k: walk(x) for k, x in v.items()}
        if isinstance(v, list):
            return [walk(x) for x in v]
        if isinstance(v, tuple):
            return tuple(walk(x) for x in v)
        return v

    return walk(value)


def _conditions(value):
    """Lower conditions while preserving Ansible's template-trust tag."""
    values = _as_list(value)
    try:
        from ansible._internal._datatag._tags import TrustedAsTemplate
    except ImportError:
        # Before data tags, Ansible used AnsibleUnsafeText.__UNSAFE__ for
        # explicit !unsafe values and treated ordinary parser strings as
        # trusted template input. Normalize that legacy representation into
        # the same wire markers used by newer cores.
        lowered = []
        for item in values:
            if isinstance(item, str) and getattr(item, "__UNSAFE__", False):
                lowered.append({"__ansiroll_untrusted_condition__": str(item)})
            elif isinstance(item, str) and ("{{" in item or "{%" in item):
                lowered.append({"__ansiroll_trusted_condition__": str(item)})
            else:
                lowered.append(item)
        return lowered
    lowered = []
    for item in values:
        if isinstance(item, str) and not TrustedAsTemplate.is_tagged_on(item):
            lowered.append({"__ansiroll_untrusted_condition__": str(item)})
        elif isinstance(item, str) and ("{{" in item or "{%" in item):
            lowered.append({"__ansiroll_trusted_condition__": str(item)})
        else:
            lowered.append(item)
    return lowered


def _collect_jinja_plugins(play, basedir):
    """Bake playbook- and role-adjacent Jinja plugin sources (filter_plugins/,
    test_plugins/, lookup_plugins/) so the compiled runtime can load them."""
    bases = [basedir]
    for role in (getattr(play, "roles", None) or []):
        path = getattr(role, "_role_path", None)
        if path:
            bases.append(path)
    plugins = []
    for base in dict.fromkeys(bases):
        for kind, sub in (("filter", "filter_plugins"), ("test", "test_plugins"),
                          ("lookup", "lookup_plugins")):
            d = os.path.join(base, sub)
            if not os.path.isdir(d):
                continue
            for fn in sorted(os.listdir(d)):
                if not fn.endswith(".py") or fn.startswith("__"):
                    continue
                try:
                    with open(os.path.join(d, fn), "r", encoding="utf-8") as fh:
                        plugins.append({"kind": kind, "name": fn[:-3],
                                        "source": fh.read()})
                except OSError:
                    continue
    return plugins or None


def _assign_runtime_ids(tasks, handlers):
    counter = [0]

    def walk(nodes):
        for node in nodes:
            if node.get("type") == "block":
                walk(node.get("block", []))
                walk(node.get("rescue", []))
                walk(node.get("always", []))
            else:
                node["runtime_id"] = "task-%d" % counter[0]
                counter[0] += 1
                if node.get("type") == "include":
                    walk(node.get("tasks", []))
                    walk(node.get("handlers", []))

    walk(tasks)
    walk(handlers)


def _assign_stable_uuids(tasks, handlers, mapping=None):
    """Replace ansible-core's random task/role UUIDs with deterministic ones.

    Only equality between the identifiers matters at runtime (output grouping,
    handler de-duplication already happened), so the first-seen order keeps
    every relation while making repeated compiles byte-identical."""
    if mapping is None:
        mapping = {}

    def stable(value):
        if value is None:
            return None
        if value not in mapping:
            mapping[value] = "00000000-0000-4000-8000-%012x" % len(mapping)
        return mapping[value]

    def walk(nodes):
        for node in nodes:
            if "uuid" in node:
                node["uuid"] = stable(node["uuid"])
            magic = node.get("role_magic")
            if isinstance(magic, dict) and "role_uuid" in magic:
                magic["role_uuid"] = stable(magic["role_uuid"])
            name_vars = node.get("handler_name_vars")
            if isinstance(name_vars, dict) and "role_uuid" in name_vars:
                role_uuid = name_vars["role_uuid"]
                if isinstance(role_uuid, dict) and "__ansiroll_unsafe__" in role_uuid:
                    role_uuid["__ansiroll_unsafe__"] = stable(role_uuid["__ansiroll_unsafe__"])
                else:
                    name_vars["role_uuid"] = stable(role_uuid)
            for key in ("block", "rescue", "always", "tasks", "handlers"):
                if node.get(key):
                    walk(node[key])

    walk(tasks)
    walk(handlers)


def _convert_handlers(blocks, actions, basedir, includes):
    seen = set()
    handlers = []
    for block_index, block in enumerate(blocks):
        for handler in block.block or []:
            # Ignore tag selection for handlers, which run when notified.
            node = _convert_node(handler, actions, basedir, includes=includes)
            if node and node.get("uuid") not in seen:
                seen.add(node.get("uuid"))
                node["handler_block"] = block_index
                if node.get("type") == "include":
                    node.update(_handler_match(handler, controller_execution=includes.controller_execution))
                handlers.append(node)
    return handlers


def _handler_blocks(play):
    blocks = list(play.handlers or [])
    compile_roles = getattr(play, "compile_roles_handlers", None)
    if compile_roles:
        try:
            blocks = list(compile_roles()) + blocks
        except Exception:
            pass
    return blocks


def _convert_node(node, actions, basedir,
                  only_tags=None, skip_tags=None, includes=None):
    from ansible.playbook.block import Block
    from ansible.playbook.task import Task

    if isinstance(node, Block):
        block_node = {
            "type": "block",
            "when": _conditions(node.when),
            "become": bool(node.become),
            "vars": _tag_untrusted(dict(node.vars or {})),
            "block": [c for c in (_convert_node(s, actions, basedir, only_tags=only_tags,
                                                skip_tags=skip_tags, includes=includes)
                                    for s in (node.block or [])) if c],
            "rescue": [c for c in (_convert_node(s, actions, basedir, only_tags=only_tags,
                                                 skip_tags=skip_tags, includes=includes)
                                     for s in (node.rescue or [])) if c],
            "always": [c for c in (_convert_node(s, actions, basedir, only_tags=only_tags,
                                                 skip_tags=skip_tags, includes=includes)
                                     for s in (node.always or [])) if c],
        }
        if not block_node["block"] and not block_node["rescue"] and not block_node["always"]:
            return None
        return block_node

    if isinstance(node, Task):
        if not _matches_tags(node, only_tags, skip_tags, includes.tag_vars):
            return None
        if node.action in ("include_tasks", "ansible.builtin.include_tasks"):
            inc = _convert_include_tasks(node, actions, basedir, only_tags,
                                         skip_tags, includes)
            if inc is not None:
                return inc
        if node.action in ("include_role", "ansible.builtin.include_role"):
            inc = _convert_include_role(node, actions, basedir, only_tags,
                                        skip_tags, includes)
            if inc is not None:
                return inc
        return _convert_task(node, actions, basedir, controller_execution=includes.controller_execution,
                             source_walk_cache=includes.source_walk_cache)
    return None


# Task objects created while expanding include_tasks, keyed by uuid; the
# strategy needs them to map result frames back to displayable tasks.
INCLUDED_TASKS = {}
# Includes currently being expanded, keyed by what makes their expansion
# identical; the value is the include_id a recursive include refers back to.
_INCLUDE_STACK = {}
# id(top-level role block) -> include_role task. IncludeRole.get_block_list
# parents the role's blocks to the include_role task. Keep the equivalent
# link for compile-time include paths and variables.
_INCLUDE_ROLE_PARENTS = {}
_INCLUDE_IDS = [0]
_UNRESOLVED_INCLUDE_VALUE = object()


def _is_templated(value):
    return isinstance(value, str) and ("{{" in value or "{%" in value)


def _has_templated_vars_files(play):
    return any(_is_templated(filename)
               for entry in _as_list(getattr(play, "vars_files", None))
               for filename in _as_list(entry))


def _loop_binding_names(loop_var, index_var, extended):
    names = {loop_var or "item", "ansible_loop_var"}
    if isinstance(index_var, dict):
        index_var = index_var.get("__ansiroll_unsafe__")
    if index_var:
        names.update((index_var, "ansible_index_var"))
    if extended:
        names.add("ansible_loop")
    return names


def _set_fact_raw_params_is_fact(task):
    from ansible.parsing.splitter import split_args

    # Delegated free-form arguments retain the same key as native Core.
    if getattr(task, "delegate_to", None):
        return True
    source = task.get_ds() or {}
    forms = (source.get("args"), source.get(task.action), source.get("action"), source.get("local_action"))
    return any(
        (isinstance(form, dict) and "_raw_params" in form)
        or (isinstance(form, str) and any(token.startswith("_raw_params=") for token in split_args(form)))
        for form in forms
    )


def _runtime_write_names(action, args, register, *, raw_params_is_fact=False):
    """Return variable writes, using None for a write with unknown names."""
    names = set(register if isinstance(register, dict) else [register]) if register else set()
    action = str(action or "").rsplit(".", 1)[-1]
    if action == "set_fact":
        names.update(None if _is_templated(key) else key
                     for key in args if key not in ("cacheable", "_variable_params"))
        if "_variable_params" in args or (
                not raw_params_is_fact and set(args) == {"_raw_params"} and _is_templated(args["_raw_params"])):
            names.add(None)
    elif action == "include_vars":
        name = args.get("name")
        names.add(name if isinstance(name, str) and name and not _is_templated(name) else None)
    return names


def _can_write_var(writes, name):
    return name in writes or None in writes


def _has_dynamic_include(nodes):
    from ansible.playbook.block import Block

    for node in nodes:
        if isinstance(node, Block):
            if any(_has_dynamic_include(group) for group in (node.block, node.rescue, node.always)):
                return True
        elif str(getattr(node, "action", "")).rsplit(".", 1)[-1] in ("include_tasks", "include_role"):
            return True
    return False


def _depends_on_vars(value, variables, matches, *, callable_globals=(), allow_plugins=True,
                     defer_unknown_lookups=False):
    """Follow Jinja variable references through known values."""
    from jinja2 import Environment, TemplateSyntaxError, meta, nodes

    env = Environment(optimized=False)
    env.globals.clear()
    env.filters.clear()
    env.tests.clear()
    seen = set()

    def placeholder(*args, **kwargs):
        return None

    def walk(value):
        if isinstance(value, dict):
            if set(value) in ({"__ansiroll_unsafe__"}, {"__ansiroll_vault__"}):
                return False
            return any(walk(item) for pair in value.items() for item in pair)
        if isinstance(value, (list, tuple)):
            return any(walk(item) for item in value)
        if not _is_templated(value):
            return False
        try:
            parsed = env.parse(value)
        except TemplateSyntaxError:
            return False
        if not allow_plugins and next(parsed.find_all((nodes.Filter, nodes.Test)), None) is not None:
            return True
        # Jinja uses its compiler to discover external names. Let it analyze
        # custom filters and tests without running any template code.
        for node in parsed.find_all(nodes.Filter):
            env.filters[node.name] = placeholder
        for node in parsed.find_all(nodes.Test):
            env.tests[node.name] = placeholder
        try:
            names = meta.find_undeclared_variables(parsed)
        except TemplateSyntaxError:
            return True
        calls = tuple(parsed.find_all(nodes.Call))
        for call in calls:
            if (not isinstance(call.node, nodes.Name)
                    or call.node.name not in names
                    or call.node.name not in ("lookup", "query", "q")):
                continue
            if not call.args or not isinstance(call.args[0], nodes.Const):
                return True
            if call.args[0].value not in ("vars", "ansible.builtin.vars", "ansible.legacy.vars"):
                # Plugins can inspect their entire variable context. An
                # opaque lookup cannot prove a controller include is stable.
                if defer_unknown_lookups:
                    return True
                continue
            if call.dyn_args is not None:
                return True
            for arg in call.args[1:]:
                if not isinstance(arg, nodes.Const) or not isinstance(arg.value, str):
                    return True
                if depends_on_name(arg.value):
                    return True
        globals_called = (names - variables.keys()).intersection(callable_globals)
        if globals_called:
            # The compiler may validate a bounded result of a direct call.
            # Reading the same global independently remains a dependency.
            callees = {id(call.node) for call in calls if isinstance(call.node, nodes.Name)}
            globals_called.difference_update(node.name for node in parsed.find_all(nodes.Name)
                                             if node.ctx == "load" and id(node) not in callees)
        return any(depends_on_name(name) for name in names - globals_called)

    def depends_on_name(name):
        if name in seen:
            return False
        seen.add(name)
        return matches(name) or (name in variables and walk(variables[name]))

    return walk(value)


class _IncludeVariables:
    def __init__(self, play_vars, all_vars, runtime_writes, *, controller_execution=False):
        self.play_vars = play_vars
        self.compile_selected_vars = play_vars
        self.all_vars = all_vars
        self.tag_vars = all_vars
        self.runtime_writes = runtime_writes
        self.controller_execution = controller_execution
        self.source_walk_cache = {}
        self.variant_writes = set()
        self.resolved_template = False
        # Replay of a known vars file can only redefine keys found in its candidates.
        self.vars_file_writes = set()
        self.vars_file_plan = None
        self.vars_file_scopes = None
        self.compile_selector_reads = set()
        self.compile_selector_extra_reads = set()
        self.build_only_selector_names = set()
        # When candidate contents are unknown, any play var can change.
        self.incomplete = False
        self.unresolved_vars_file = False

    def record_writes(self, blocks):
        from ansible.playbook.block import Block
        from ansible.playbook.task import Task

        for node in blocks or ():
            if isinstance(node, Block):
                self.record_writes(node.block)
                self.record_writes(node.rescue)
                self.record_writes(node.always)
            elif isinstance(node, Task):
                args = node.args or {}
                raw_params_is_fact = ("_raw_params" in args and node.action.rsplit(".", 1)[-1] == "set_fact"
                                      and _set_fact_raw_params_is_fact(node))
                self.runtime_writes.update(
                    _runtime_write_names(node.action, args, node.register, raw_params_is_fact=raw_params_is_fact)
                )


def _include_ref(key):
    """Return the include_id of an in-progress expansion of the same content."""
    return _INCLUDE_STACK.get(key)


def _new_include_id():
    _INCLUDE_IDS[0] += 1
    return "include-%d" % _INCLUDE_IDS[0]


class _AppliedExecutionFlag(str):
    """An inherited flag whose value is resolved by the include invocation."""


def _is_execution_flag_template(value, keyword):
    return _is_templated(value) or (keyword in ("check_mode", "become") and isinstance(value, str) and "{#" in value)


def _include_apply_flags(task, keywords, *, role=False):
    # Looped include_tasks keeps the original apply mapping; include_role
    # finalizes it separately for each item before expanding the role.
    if _core_version() < (2, 19) or (task.loop is not None and not role):
        return {}
    applied = (task.args or {}).get("apply")
    if not isinstance(applied, dict):
        return {}
    flags = {key: _tag_untrusted(applied[key]) for key in keywords
             if _is_execution_flag_template(applied.get(key), key)}
    if not flags:
        return {}
    fallbacks = {}
    for key in flags:
        inherited = task._get_parent_attribute(key, omit=True)
        fallback = _execution_omit_fallback(inherited, keyword=key, task=task)
        if (key == "check_mode" and _is_execution_flag_template(inherited, key)
                and not isinstance(inherited, _AppliedExecutionFlag)):
            fallback = {"__ansiroll_raw_apply_check_mode__": fallback}
        fallbacks[key] = fallback
    return {"apply_flags": flags, "apply_omit_fallback": fallbacks}


def _bind_include_apply_flags(parent, options):
    for key in options.get("apply_flags", ()):
        value = _AppliedExecutionFlag(getattr(parent, key))
        value.keyword = key
        if key == "become":
            value.caller_fallback = options["apply_omit_fallback"][key]
        setattr(parent, key, value)



def _vars_file_simple_field(source):
    """Recognize a filename with one interpolated name and an optional default."""
    from jinja2 import Environment, TemplateSyntaxError, nodes

    try:
        body = Environment().parse(os.path.expanduser(source)).body
    except TemplateSyntaxError:
        return None
    if len(body) != 1 or not isinstance(body[0], nodes.Output):
        return None
    pieces = []
    field = None
    fallback = None
    for part in body[0].nodes:
        if isinstance(part, nodes.TemplateData):
            pieces.append(re.escape(part.data))
            continue
        if isinstance(part, nodes.Filter) and part.name in ("default", "d"):
            if (part.kwargs or part.dyn_args or part.dyn_kwargs or len(part.args) > 2
                    or any(not isinstance(arg, nodes.Const) for arg in part.args)):
                return None
            default = part.args[0].value if part.args else ""
            fallback = ("" if default is None else str(default), bool(len(part.args) == 2 and part.args[1].value))
            part = part.node
        if field is not None or not isinstance(part, nodes.Name):
            return None
        field = part.name
        pieces.append(r"([^/]*)")
    return (field, re.compile("".join(pieces)), fallback) if field is not None else None


def _vars_file_variant_choices(entry, scope, constraints):
    if not isinstance(entry, dict):
        yield entry, constraints
        return

    fields = [(name, _vars_file_simple_field(name)) for name in entry["names"]]
    can_skip = False
    for name, field in fields:
        if not _is_templated(name):
            if entry.get("checked_paths", {}).get(name):
                break
        elif field is None or not (field[2] or field[0] in constraints or field[0] in scope):
            can_skip = True
    if can_skip:
        yield [], constraints

    directories = [folder for path in entry["dirs"] for folder in (
        (os.path.join(path, entry["subdir"]), path) if entry.get("subdir") else (path,))]
    matched = False
    for path, data in entry["files"].items():
        spellings = [path, *(os.path.relpath(path, directory) for directory in directories)]
        matching = set()
        default_matches = set()
        for _, field in fields:
            if field is not None:
                name, pattern, fallback = field
                for spelling in spellings:
                    match = pattern.fullmatch(spelling)
                    if match is not None:
                        matching.add((name, match[1]))
                        if fallback is not None and fallback[0] == match[1] and (
                                name not in scope or fallback[1] and not scope[name]):
                            default_matches.add((name, match[1]))
        if not matching:
            matched = True
            if isinstance(data, list):
                yield data, constraints
        else:
            for name, value in sorted(matching):
                if name in constraints and constraints[name] is None:
                    authored = scope.get(name)
                    if ((name, value) in default_matches or not isinstance(authored, str)
                            or _is_templated(authored) or authored == value):
                        matched = True
                        if isinstance(data, list):
                            yield data, constraints
                    continue
                if constraints.get(name, value) != value:
                    continue
                matched = True
                if not isinstance(data, list):
                    continue
                yield data, {**constraints, name: value}
                if name not in constraints and (scope.get(name) == value or (name, value) in default_matches):
                    # This file can be chosen without a launch override, so
                    # a later assignment can supply the next filename's selector.
                    yield data, {**constraints, name: None}
    if not matched and not can_skip and all(field is not None for _, field in fields) and _core_version() >= (2, 15):
        # Modern Core keeps the preceding vars when no templated candidate exists.
        yield [], constraints


def _include_variant_key(task, sources, includes, *, portable=False):
    rendered = tuple(_template_include_filename(task, source, includes, runtime_portable=portable)
                     if _is_templated(source) else source for source in sources)
    if all(isinstance(name, str) and not _is_templated(name) for name in rendered):
        return rendered[0] if len(rendered) == 1 else rendered
    return None


def _vars_file_include_variants(task, sources, includes):
    """Render the filename with each distinct assignment to its file-backed inputs."""
    from ansible.utils.vars import combine_vars
    from .runtime import _GATHER_STRING_METHODS, _selector_template_sources, _vars_input_at

    if not (includes.vars_file_plan or includes.vars_file_scopes) or not includes.vars_file_writes or includes.incomplete:
        return {}, ()
    paths = set()
    for source in sources:
        if _gather_timeout_dependencies(source, {}, _GATHER_STRING_METHODS, selector=True, paths=paths) is None:
            return {}, ()
    role_defaults, role_vars = _role_vars(task)
    task_vars, params = _include_scope(task)
    values = [role_defaults, role_vars, task_vars, params, _role_params(task),
              task.get_variable_manager().extra_vars]
    if includes.vars_file_scopes is None:
        authored, entries = includes.vars_file_plan
        values.append(authored)
        values.extend(mapping for entry in entries
                      for candidate in (entry["files"].values() if isinstance(entry, dict) else (entry,))
                      if isinstance(candidate, list)
                      for mapping in candidate)
    else:
        authored, entries = {}, ()
        values.extend(includes.vars_file_scopes)
    pending = list(paths)
    while pending:
        name, path = pending.pop()
        for mapping in values:
            for alias, _, _ in _selector_template_sources(mapping.get(name), path):
                reads = set()
                dependencies = _gather_timeout_dependencies(
                    alias, {}, _GATHER_STRING_METHODS, selector=True, allow_controller=True, paths=reads)
                if dependencies is None:
                    continue
                extra = reads - paths
                paths.update(extra)
                pending.extend(extra)
    names = {name for name, _ in paths}
    if not names & includes.vars_file_writes:
        return {}, ()

    scopes = includes.vars_file_scopes
    if scopes is None:
        states = [(authored, {})]
        ordered_paths = sorted(paths, key=repr)
        for entry in entries:
            expanded = {}
            projected = set()
            for scope, constraints in states:
                for candidate, binding in _vars_file_variant_choices(entry, scope, constraints):
                    merged = scope
                    for mapping in candidate:
                        merged = combine_vars(merged, mapping)
                    expanded.setdefault((repr(merged), tuple(sorted(binding.items()))), (merged, binding))
                    if len(expanded) > 4096:
                        raise ValueError("too many vars-file replay states for include_tasks; simplify the file selectors")
                    projected.add(tuple(repr(_vars_input_at(merged, key, path)) for key, path in ordered_paths))
                    if len(projected) > 256:
                        return {}, ()
            states = expanded.values()
        scopes = [{**scope, **{name: value for name, value in binding.items() if value is not None}}
                  for scope, binding in states]
    variants = {}
    for scope in scopes:
        branch = _IncludeVariables(
            _native_include_values(scope), includes.all_vars, includes.runtime_writes | includes.variant_writes)
        key = _include_variant_key(task, sources, branch, portable=True)
        if key is not None:
            variants.setdefault(key, []).append(scope)
    result = {}
    for filename, candidates in variants.items():
        result[filename] = _include_variant_branch(includes, candidates[0], candidates)
    return result, sorted(names)


def _include_variant_branch(includes, base_scope, candidates):
    branch = _IncludeVariables(
        _native_include_values(base_scope), includes.all_vars, includes.runtime_writes | includes.variant_writes,
        controller_execution=includes.controller_execution)
    branch.source_walk_cache = includes.source_walk_cache
    branch.vars_file_scopes = candidates
    branch.vars_file_writes = {
        key for scope in candidates for key in scope.keys() | base_scope.keys()
        if key not in base_scope or key not in scope or scope[key] != base_scope[key]
    }
    return branch


def _record_build_only_selector_reads(includes, higher_layers, reads):
    from ansible.constants import DEFAULT_HASH_BEHAVIOUR
    from .runtime import _clear_vars_file_blocks, _vars_file_reads_blocked

    merge_hashes = DEFAULT_HASH_BEHAVIOUR == "merge"
    replay_inputs = dict.fromkeys(includes.build_only_selector_names, frozenset())
    for layer in higher_layers:
        _clear_vars_file_blocks(replay_inputs, layer, merge_hashes)
    includes.compile_selector_reads.update(read for read in reads if _vars_file_reads_blocked(replay_inputs, [read]))
    # Launch extra vars can override even a binding shielded from replay by
    # the child's own vars. With replace semantics a whole mapping can change.
    includes.compile_selector_extra_reads.update((name, path if merge_hashes else ())
                                                for name, path in reads if name not in _MAGIC_VAR_NAMES)


def _convert_include_tasks(task, actions, basedir, only_tags, skip_tags, includes):
    """Expand an include and any bodies selected by replayed vars files."""
    args = task.args or {}
    raw_fname = args.get("_raw_params") or args.get("file")
    if not isinstance(raw_fname, str):
        return None
    fname = _template_include_filename(task, raw_fname, includes) if _is_templated(raw_fname) else raw_fname
    if fname is not None and (not isinstance(fname, str) or _is_templated(fname)):
        return None
    if includes.build_only_selector_names and _is_templated(raw_fname):
        # This child is baked into a build-only parent body. Guard the
        # vars-file inputs it used even when the parent's filename is unchanged.
        variables, higher_layers = _include_template_variables(task, includes)
        reads, unknown_lookup = set(), set()
        if (_gather_timeout_dependencies(raw_fname, variables, selector=True, allow_controller=True,
                                         paths=reads, unknown_lookup=unknown_lookup) is None or unknown_lookup):
            reads.update((name, ()) for name in includes.build_only_selector_names)
        _record_build_only_selector_reads(includes, higher_layers, reads)
    parents = tuple(path for path, dynamic in _parent_include_paths(_include_parent(task)) if dynamic)
    if fname is None or (parents and includes.vars_file_scopes is not None):
        sources = (raw_fname, *parents)
        variants, inputs = _vars_file_include_variants(task, sources, includes)
        if fname is None and not variants and any(
                value is _UNRESOLVED_INCLUDE_VALUE for value in _include_scope(task)[0].values()):
            node = _convert_task(task, actions, basedir, controller_execution=includes.controller_execution)
            node["_deferred_apply_include"] = True
            node["fallback_reason"] = "include_tasks with runtime apply variables requires core linear"
            return node
        if variants or fname is None:
            return _expand_include_variants(
                task, sources, variants, inputs, actions, basedir, only_tags, skip_tags, includes)
    path = _include_tasks_path(task, fname, includes)
    expanded = _expand_include_tasks(task, raw_fname, fname, path, actions, basedir, only_tags, skip_tags, includes)
    if expanded is None and includes.controller_execution and _has_templated_vars_files(_play_of(task)):
        return _expand_include_variants(task, (raw_fname,), {}, None, actions, basedir, only_tags, skip_tags, includes)
    return expanded


def _expand_include_variants(task, sources, variants, inputs, actions, basedir, only_tags, skip_tags, includes):
    if not variants and (includes.incomplete or includes.unresolved_vars_file):
        node = _convert_task(task, actions, basedir)
        node["vars_file_include_fallback"] = True
        node["fallback_reason"] = "vars-file task selection requires core linear"
        return node
    raw_fname = sources[0]
    build_only = not variants
    default_key = None
    default_inputs = None
    if includes.compile_selected_vars is not None:
        default = _IncludeVariables(
            includes.compile_selected_vars, includes.all_vars, includes.runtime_writes | includes.variant_writes,
            controller_execution=includes.controller_execution)
        default.source_walk_cache = includes.source_walk_cache
        default_key = _include_variant_key(task, sources, default)
        if default_key is not None and (default_key not in variants or
                                        _include_variant_key(task, sources, default, portable=True) != default_key):
            default_inputs = _compile_include_inputs(task, sources, default)
            if build_only and default_inputs is None:
                return None
            if default_key in variants:
                # The same parent filename does not imply the same bindings
                # for its child includes and imports.
                scopes = variants[default_key].vars_file_scopes
                variants[default_key] = _include_variant_branch(includes, default.play_vars,
                                                                [default.play_vars, *scopes])
            else:
                if build_only:
                    default.build_only_selector_names = includes.vars_file_writes
                variants[default_key] = default
    bodies = []
    apply_metadata = {}
    writes = set()
    role = getattr(task, "_role", None)
    roots = {os.path.realpath(basedir)}
    if role is not None:
        roots.add(os.path.realpath(role._role_path))
    pending = [(key, branch, key == default_key, ()) for key, branch in reversed(tuple(variants.items()))]
    while pending:
        key, branch, build_selected, known_reads = pending.pop()
        fname = key if isinstance(key, str) else key[0]
        branch.compile_selected_vars = includes.compile_selected_vars if build_selected else None
        if build_selected:
            branch.play_vars = includes.compile_selected_vars
        variant_actions = set()
        try:
            path = _include_tasks_path(task, fname, branch)
            if not path or (not build_selected and not any(
                    os.path.commonpath((root, os.path.realpath(path))) == root for root in roots)):
                continue
            variant_task = task.copy(exclude_parent=True)
            variant_task._parent = task._parent
            if _core_version() >= (2, 19):
                # Modern Core keeps the selected directory in the parent include.
                variant_task._ansiroll_include_variant_filename = fname
            expanded = _expand_include_tasks(variant_task, raw_fname, fname, path,
                                             variant_actions, basedir, only_tags, skip_tags, branch)
        except Exception:
            if build_selected:
                raise
            continue
        selector_names = (branch.build_only_selector_names if build_only
                          else includes.vars_file_writes | branch.vars_file_writes)
        reads = set(known_reads) | {
            (name, path) for name, path in branch.compile_selector_reads if name in selector_names
        }
        variant_inputs = None
        if build_only and reads:
            variables, _ = _include_template_variables(task, branch)
            reads.difference_update((name, path) for name, path, _, _ in default_inputs)
            default_inputs.extend(_include_input_snapshot(variables, sorted(reads, key=repr)))
        elif reads:
            reads = sorted(reads, key=repr)
            variant_inputs, selected, alternatives = _partition_include_import_scopes(task, branch, reads)
            if alternatives:
                if len(pending) + len(bodies) + len(alternatives) >= 256:
                    raise ValueError("too many static import bindings for include_tasks")
                # Re-expand each group in isolation so static imports resolve
                # in its scope, even when they share an entry path.
                groups = [(branch.play_vars, selected, build_selected)]
                groups.extend((scopes[0], scopes, False) for scopes in alternatives)
                pending.extend(
                    (key, _include_variant_branch(includes, scope, scopes), selected_at_build, reads)
                    for scope, scopes, selected_at_build in reversed(groups)
                )
                continue
        if expanded is not None and expanded.get("type") == "include":
            actions.update(variant_actions)
            writes.update(branch.runtime_writes | branch.variant_writes)
            body = {"type": "block", "block": expanded["tasks"], "include_variant": _include_variant_label(key),
                    "include_id": expanded.get("include_id"), "tasks_ref": expanded.get("tasks_ref"),
                    "include_build_selected": build_selected}
            if variant_inputs is not None:
                body["include_variant_inputs"] = variant_inputs
            bodies.append(body)
            apply_metadata = {key: expanded[key] for key in ("apply_flags", "apply_omit_fallback", "apply_vars")
                              if key in expanded}
    if not bodies:
        return None
    includes.variant_writes.update(writes - includes.runtime_writes)
    includes.resolved_template = True
    role_defaults, role_vars = _role_vars(task)
    node = _include_node(task, "include_tasks", raw_fname, basedir, role_defaults, role_vars, bodies, None, None)
    node.update(apply_metadata)
    node["include_selector"] = _tag_untrusted(raw_fname)
    if len(sources) > 1:
        node["include_parent_selectors"] = _tag_untrusted(list(sources[1:]))
    node["include_selector_inputs"] = sorted(set(inputs) | {
        name for body in bodies for name, _, _, _ in body.get("include_variant_inputs", ())
    })
    node["compile_selection"] = _include_variant_label(default_key)
    if build_only:
        node["include_build_only"] = True
        extra_reads = variants[default_key].compile_selector_extra_reads
        if extra_reads:
            node["include_compile_extra_inputs"] = _include_input_snapshot(
                task.get_variable_manager().extra_vars, sorted(extra_reads, key=repr))
    if default_inputs is not None and any(variant["include_variant"] == node["compile_selection"] for variant in bodies):
        node["include_compile_inputs"] = default_inputs
        node["include_selector_inputs"] = sorted(set(node["include_selector_inputs"]) |
                                                 {name for name, _, _, _ in default_inputs})
    return node


def _include_variant_label(key):
    return list(key) if isinstance(key, tuple) else key


def _partition_include_import_scopes(task, branch, reads):
    variables, _ = _include_template_variables(task, branch)
    selected_inputs = _include_input_snapshot(variables, reads)
    partitions = {}
    for scope in branch.vars_file_scopes or ():
        sample = _IncludeVariables(_native_include_values(scope), branch.all_vars, set())
        variables, _ = _include_template_variables(task, sample)
        signature = repr(_include_input_snapshot(variables, reads))
        partitions.setdefault(signature, []).append(scope)
    selected_scopes = partitions.pop(repr(selected_inputs), [])
    return selected_inputs, selected_scopes, list(partitions.values())


def _compile_include_inputs(task, sources, includes):
    variables, _ = _include_template_variables(task, includes)
    paths = set()
    for source in sources:
        if _gather_timeout_dependencies(source, variables, selector=True, allow_controller=True, paths=paths) is None:
            return None
    return _include_input_snapshot(variables, sorted(paths, key=repr))


def _include_input_snapshot(variables, paths):
    from .runtime import _MISSING_VARS_FILE_INPUT, _vars_input_at

    inputs = []
    for name, path in paths:
        value = _vars_input_at(variables, name, path)
        if value is _MISSING_VARS_FILE_INPUT:
            inputs.append((name, path, False, None))
        else:
            inputs.append((name, path, True, _tag_untrusted(value, template_syntax_only=True)))
    return inputs
@contextmanager
def _include_source_loader(loader, plaintext_only, roots):
    original = vars(loader).get("load_from_file")
    if not plaintext_only:
        yield
        return
    if getattr(original, "_ansiroll_plaintext_guard", False):
        previous_roots = original._ansiroll_plaintext_roots
        original._ansiroll_plaintext_roots = previous_roots | set(roots)
        try:
            yield
        finally:
            original._ansiroll_plaintext_roots = previous_roots
        return

    import sys
    from ansible.playbook.role import Role

    def read(path, *args, **kwargs):
        resolved = loader.path_dwim(path)
        physical = os.path.realpath(resolved)
        permitted = read._ansiroll_plaintext_roots.copy()
        frame = sys._getframe(1)
        while frame is not None:
            if frame.f_code is Role._load_role_data.__code__:
                # Core has already resolved this role, including metadata dependencies.
                permitted.add(os.path.realpath(frame.f_locals["self"]._role_path))
            frame = frame.f_back
        if not any(os.path.commonpath((root, physical)) == root for root in permitted):
            raise ValueError("runtime-only task source is outside the playbook and role directories")
        return _rewrite_includes(_load_plain_ansible_source(physical, opener=_open_linked_role_source))

    read._ansiroll_plaintext_guard = True
    read._ansiroll_plaintext_roots = set(roots)
    loader.load_from_file = read
    try:
        yield
    finally:
        if original is None:
            del loader.load_from_file
        else:
            loader.load_from_file = original


@contextmanager
def _include_import_scope(task, includes):
    """Give the native import parser the candidate's play bindings."""
    from ansible import constants as C
    from ansible.playbook.task_include import TaskInclude

    controller_scope = includes.controller_execution and _has_templated_vars_files(_play_of(task))
    native_scope = (not controller_scope and includes.vars_file_scopes is None
                    and includes.compile_selected_vars is not None)
    if native_scope and not includes.build_only_selector_names:
        yield
        return

    manager = task.get_variable_manager()
    original = vars(manager).get("get_vars")
    get_vars = manager.get_vars

    def scoped_get_vars(*args, **kwargs):
        current = kwargs.get("task")
        play = kwargs.get("play")
        if play is not None and not native_scope and (current is not None or controller_scope):
            candidate_play = play.copy()
            candidate_play.vars = includes.play_vars
            candidate_play.vars_files = []
            kwargs["play"] = candidate_play
        variables = get_vars(*args, **kwargs)
        if current is not None and current.action in (*C._ACTION_IMPORT_TASKS, *C._ACTION_IMPORT_ROLE):
            # The native parser templates the operand and its ancestry before
            # opening a file. Validate both before it can run controller lookups.
            sources = [current.args]
            if current.action in C._ACTION_IMPORT_ROLE:
                sources.extend((current._role_name, current._from_files, current.vars))
            parent = _include_parent(current)
            while parent is not None:
                if isinstance(parent, TaskInclude):
                    sources.append(parent.args.get("_raw_params"))
                parent = _include_parent(parent)
            from .runtime import _selector_template_sources

            templates = [source for value in sources for source, _, _ in _selector_template_sources(value)]
            if controller_scope and any(not _is_literal_include_template(source) for source in templates):
                raise ValueError("templated imports with dynamic vars files require core linear")
            selector_reads = set()
            for source in templates:
                reads, unknown_lookup = set(), set()
                if _gather_timeout_dependencies(
                        source, variables, selector=True, allow_controller=True, computed=set(), paths=reads,
                        unknown_lookup=unknown_lookup if native_scope else None) and not unknown_lookup:
                    selector_reads.update(reads)
                else:
                    names = includes.build_only_selector_names if native_scope else includes.vars_file_writes
                    selector_reads.update((name, ()) for name in names)
                    if native_scope:
                        selector_reads.update(reads)
            if native_scope:
                _, higher_layers = _include_template_variables(current, includes)
                _record_build_only_selector_reads(includes, higher_layers, selector_reads)
            else:
                includes.compile_selector_reads.update(selector_reads)
            if includes.compile_selected_vars is None:
                variables = _portable_include_scope(current, templates, variables)
                if variables is None:
                    raise ValueError("runtime-only import uses a controller-only template")
        return variables

    manager.get_vars = scoped_get_vars
    try:
        yield
    finally:
        if original is None:
            del manager.get_vars
        else:
            manager.get_vars = original


def _expand_include_tasks(task, raw_fname, fname, path, actions, basedir, only_tags, skip_tags, includes):
    if path is None or not os.path.exists(path):
        return None
    args = task.args or {}
    role = getattr(task, "_role", None)
    physical_path = os.path.realpath(path)
    scope = _include_scope_key(task)
    stable_template = None
    if raw_fname != fname and (getattr(task, "_ansiroll_stable_include", False)
                              or _is_literal_include_template(raw_fname)):
        stable_template = raw_fname
    key = ("tasks", physical_path, _include_path_spelling(path),
           id(role) if role is not None else None, _is_handler(task),
           _include_search_context(task, stable_template, fname), scope, repr(args.get("apply")),
           bool(args.get("apply")) and task.loop is not None)
    ref = _include_ref(key)
    if ref is None and _too_many_include_contexts(key):
        return _unresolved_recursive_include(task, actions, basedir)
    include_id = None
    tasks = []
    apply_options = _include_apply_flags(task, ("check_mode", "diff", "no_log", "become"))
    applied = args.get("apply") or {}
    render_apply = _core_version() >= (2, 19) and task.loop is None
    if ref is None:
        try:
            from ansible.playbook.helpers import load_list_of_blocks
            handler = _is_handler(task)
            parent = task
            if args.get("apply"):
                include = task.copy(exclude_parent=True)
                include._parent = task._parent
                include.args = dict(args, apply=dict(args["apply"]))
                parent = include.build_parent_block()
                if render_apply and parent.vars:
                    parent._ansiroll_apply_filename_vars = _compile_apply_filename_vars(task, parent.vars, includes)
            roots = [os.path.realpath(basedir)]
            if role is not None:
                roots.append(os.path.realpath(role._role_path))
            with _include_source_loader(task._loader, includes.compile_selected_vars is None, roots), _include_import_scope(task, includes):
                try:
                    data = task._loader.load_from_file(path, trusted_as_template=True)
                except TypeError:  # older ansible-core without the trust kwarg
                    data = task._loader.load_from_file(path)
                blocks = load_list_of_blocks(
                    data, play=_play_of(task), task_include=parent, role=task._role,
                    use_handlers=handler, variable_manager=task.get_variable_manager(),
                    loader=task._loader)
        except Exception:
            return None
        includes.record_writes(blocks)
        nested_includes = _register_included(blocks)
        if raw_fname != fname and all(
            ((nested.args or {}).get("_raw_params") or (nested.args or {}).get("file")) == raw_fname
            and _include_scope_key(nested) == scope
            for nested in nested_includes
        ):
            # This expansion searches for the same template in the same scope
            # at every include site. A different child could rebind that
            # template and make even repeated ancestor paths significant.
            for nested in nested_includes:
                nested._ansiroll_stable_include = True
        include_id = _new_include_id()
        _bind_include_apply_flags(parent, apply_options)
        _INCLUDE_STACK[key] = include_id
        try:
            with _include_source_loader(task._loader, includes.compile_selected_vars is None, roots):
                tasks = [c for c in (_convert_node(b, actions, basedir, only_tags=only_tags,
                                                   skip_tags=skip_tags, includes=includes)
                                     for b in blocks) if c]
        finally:
            _INCLUDE_STACK.pop(key, None)
        if parent is not task and parent.vars and tasks and not render_apply:
            tasks = [{"type": "block", "vars": _tag_untrusted(dict(parent.vars)), "block": tasks}]
    role_defaults, role_vars = _role_vars(task)
    node = _include_node(task, "include_tasks", fname, basedir,
                         role_defaults, role_vars, tasks, include_id, ref)
    if render_apply and applied.get("vars"):
        node["apply_vars"] = _tag_untrusted(applied["vars"])
    node.update(apply_options)
    return node


def _include_node(task, action, fname, basedir, role_defaults, role_vars,
                  tasks, include_id, ref, handlers=None):
    node = {
        "type": "include",
        "uuid": task._uuid,
        "name": task.name or action,
        "action": action,
        "register": _register_of(task),
        **_ignore_errors_keywords(task),
        **_execution_keyword(task, "no_log"),
        "run_once": getattr(task, "run_once", None),
        "file": fname,
        "when": _conditions(task.when),
        "loop": _tag_loop_values(task, _loop_of(task, basedir)),
        "loop_var": _loop_var(task),
        "index_var": _index_var(task),
        **_loop_control(task),
        "vars": _tag_untrusted(dict(task.vars or {})),
        "role_defaults": _tag_untrusted(role_defaults),
        "role_vars": _tag_untrusted(role_vars),
        "role_params": _tag_untrusted(_role_params(task)),
        "become": bool(task.become),
        "tasks": tasks,
    }
    if action == "include_role":
        node["handlers"] = handlers or []
        # The runtime overlay already has the enclosing invocations' evaluated
        # parameters and live loop bindings. Preserve this role's own params.
        node["include_params"] = _tag_untrusted(task.copy(exclude_parent=True).get_include_params())
        if _core_version() < (2, 17):
            # Older linear strategies do not count successful role includes in ok.
            node["tally_include_ok"] = False
    if include_id is not None:
        node["include_id"] = include_id
    if ref is not None:
        # A recursive include (terminated at runtime, e.g. by `when`): reuse
        # the expansion of the enclosing include instead of unrolling forever.
        node["tasks_ref"] = ref
    return node


def _is_handler(task):
    try:
        from ansible.playbook.handler import Handler
    except ImportError:
        return False
    return isinstance(task, Handler)


def _include_parent(obj):
    parent = getattr(obj, "_parent", None)
    if parent is None:
        parent = _INCLUDE_ROLE_PARENTS.get(id(obj))
    return parent


def _parent_include_paths(obj):
    """Yield enclosing include directories, or raw filenames to template."""
    from ansible.playbook.role_include import IncludeRole
    from ansible.playbook.task_include import TaskInclude

    while obj is not None:
        if isinstance(obj, IncludeRole):
            yield getattr(obj, "_role_path", None) or "", False
        elif isinstance(obj, TaskInclude):
            raw = (getattr(obj, "_ansiroll_include_variant_filename", None)
                   or (obj.args or {}).get("_raw_params") or (obj.args or {}).get("file"))
            if isinstance(raw, str) and ("{{" in raw or "{%" in raw):
                yield raw, True
            else:
                yield os.path.dirname(raw) if isinstance(raw, str) else "", False
        obj = _include_parent(obj)


def _next_include_dir(parent_dir, cumulative_path):
    if cumulative_path is not None and not os.path.isabs(cumulative_path):
        return os.path.join(parent_dir, cumulative_path)
    return parent_dir


def _include_path_spelling(path):
    # Keep aliases and parent traversals, both of which can affect resolution.
    root = "//" if path.startswith("//") and not path.startswith("///") else ""
    if not root and os.path.isabs(path):
        root = "/"
    return root + "/".join(part for part in path.split("/") if part not in ("", "."))


def _include_search_context(task, stable_template=None, fname=None):
    # Descendants search using this include's argument followed by its ancestors'
    # arguments. Preserve both the relative prefix (which a child can extend)
    # and the ordered paths after the first absolute reset.
    paths = [(path if dynamic else _include_path_spelling(path), dynamic)
             for path, dynamic in _parent_include_paths(task)]
    if any(dynamic for _, dynamic in paths):
        # A descendant can override variables in an ancestor's filename.
        # Keep the templates distinct unless the recursive expansion can
        # establish that the filename binding stays the same.
        context = []
        for entry in paths:
            path, dynamic = entry
            directory = path
            if dynamic:
                directory = _include_path_spelling(os.path.dirname(fname)) if path == stable_template else None
            if directory == "" and context[-1:] == [entry]:
                continue
            # An absolute parent resets the cumulative path. The first
            # occurrence can still consume a preceding relative suffix.
            if directory and os.path.isabs(directory) and context[-2:] == [entry, entry]:
                continue
            context.append(entry)
        return tuple(context)

    relative, remaining = {}, {}
    cumulative_path = None
    candidates = relative
    for path, _ in paths:
        cumulative_path = _next_include_dir(path, cumulative_path)
        candidates[_include_path_spelling(cumulative_path)] = None
        if os.path.isabs(path):
            candidates = remaining
    return tuple(relative), tuple(remaining)


def _include_scope(task):
    from ansible.playbook.task_include import TaskInclude

    parents = []
    while task is not None:
        parents.append(task)
        task = _include_parent(task)
    scope, params = {}, {}
    for parent in reversed(parents):
        variables = getattr(parent, "_ansiroll_apply_filename_vars", parent.vars) or {}
        scope.update(variables)
        if isinstance(parent, TaskInclude):
            params.update(variables)
    return scope, params


def _include_scope_key(task):
    keywords = ("become_user", "ignore_errors", "ignore_unreachable", "environment", "tags", "run_once")
    return (
        *(repr(sorted(scope.items())) for scope in _include_scope(task)),
        tuple(repr(getattr(task, key, None)) for key in keywords),
        tuple(repr(_execution_keyword(task, key)) for key in ("check_mode", "diff", "no_log", "become")),
        # A null parent and no parent both look unset on the include
        # itself, but a child task that returns omit distinguishes them.
        repr(task._get_parent_attribute("check_mode")),
    )


def _too_many_include_contexts(key):
    # Relative ancestry can grow on every recursive call. If it never repeats,
    # stop expansion without substituting a task graph from a different context.
    return sum(active[:2] == key[:2] for active in _INCLUDE_STACK) >= 32


def _unresolved_recursive_include(task, actions, basedir):
    node = _convert_task(task, actions, basedir)
    node["fallback_reason"] = "recursive include search context did not stabilize"
    return node


def _include_tasks_path(task, include_target, includes):
    """Resolve an include_tasks file like IncludedFile.process_include_results
    (ansible/playbook/included_file.py) does for the controller."""
    loader = task._loader
    role = getattr(task, "_role", None)
    dirname = "handlers" if _is_handler(task) else "tasks"
    include_file = None
    cumulative_path = None
    for parent_path, dynamic in _parent_include_paths(_include_parent(task)):
        if dynamic:
            rendered = _template_include_filename(task, parent_path, includes)
            parent_path = os.path.dirname(rendered) if isinstance(rendered, str) else ""
        cumulative_path = _next_include_dir(parent_path, cumulative_path)
        if role is not None:
            new_basedir = os.path.join(role._role_path, dirname, cumulative_path)
            candidates = [
                loader.path_dwim_relative(role._role_path, dirname, include_target,
                                          is_role=True),
                loader.path_dwim_relative(new_basedir, dirname, include_target,
                                          is_role=True),
            ]
            for include_file in candidates:
                if os.path.exists(include_file):
                    break
        else:
            include_file = loader.path_dwim_relative(
                loader.get_basedir(), cumulative_path, include_target)
        if os.path.exists(include_file):
            break
    if include_file is None:
        if role is not None:
            include_file = loader.path_dwim_relative(
                role._role_path, dirname, include_target, is_role=True)
        else:
            include_file = loader.path_dwim(include_target)
    return include_file


_MAGIC_VAR_NAMES = frozenset((
    "role_path", "role_name", "playbook_dir", "inventory_dir", "inventory_file", "inventory_hostname",
    "groups", "hostvars", "ansible_play_hosts", "ansible_play_batch",
))


def _template_include_filename(task, value, includes, *, runtime_portable=False):
    """Resolve an include filename using Ansible's own templar and precedence."""
    resolved = _template_include_value(task, value, includes, runtime_portable=runtime_portable)
    if isinstance(resolved, str) and not _is_templated(resolved):
        includes.resolved_template = True
    return None if resolved is _UNRESOLVED_INCLUDE_VALUE else resolved


def _compile_apply_filename_vars(task, variables, includes, *, portable=False):
    """Project non-looped apply bindings into the filename resolver's scope."""
    compiled = {}
    for name, value in variables.items():
        if not _contains_dynamic_value(value):
            compiled[name] = value
            continue
        # Templating a mapping lets Core drop an omitted value just as it does
        # when finalizing the original apply arguments.
        rendered = _template_include_value(task, {name: value}, includes, portable=portable)
        if rendered is _UNRESOLVED_INCLUDE_VALUE:
            compiled[name] = rendered
        else:
            compiled.update(rendered)
    return compiled


def _include_template_variables(task, includes):
    from ansible.utils.vars import combine_vars

    role_defaults, role_vars = _role_vars(task)
    extra_vars = task.get_variable_manager().extra_vars
    task_vars, include_params = _include_scope(task)
    role_params = _role_params(task)
    variables = {}
    for layer in (role_defaults, includes.play_vars, includes.all_vars or {}, role_vars,
                  task_vars, role_params, include_params, extra_vars):
        variables = combine_vars(variables, layer)
    variables["playbook_dir"] = task._loader.get_basedir()
    return variables, (role_vars, task_vars, role_params, include_params, extra_vars)


def _portable_include_scope(task, sources, variables):
    from ansible.errors import AnsibleError
    from ansible.plugins.loader import filter_loader, lookup_loader, test_loader
    from ansible.plugins.lookup import vars as builtin_vars

    from .runtime import _GATHER_STRING_METHODS

    roots = [*task.get_search_path(), task._loader.get_basedir()]

    @lru_cache(maxsize=None)
    def builtin_lookup(alias):
        if alias != "ansible.builtin.vars" and any(
                os.path.lexists(os.path.join(root, "lookup_plugins", "vars.py")) for root in roots):
            return False
        try:
            resolved = lookup_loader.find_plugin_with_context(alias).plugin_resolved_path
        except (AnsibleError, ImportError):
            return False
        return bool(resolved and os.path.realpath(resolved) == os.path.realpath(builtin_vars.__file__))

    @lru_cache(maxsize=None)
    def builtin_jinja_path(kind):
        # Core can import plugin modules just to discover which names they export.
        loader = filter_loader if kind == "filter" else test_loader
        directories = [entry.path for entry in loader._get_paths_with_context() if not entry.internal]
        directories.extend(os.path.join(root, kind + "_plugins") for root in roots)
        for directory in set(directories):
            try:
                with os.scandir(directory) as entries:
                    if any(entry.name.endswith(".py") for entry in entries):
                        return False
            except (FileNotFoundError, NotADirectoryError):
                continue
            except OSError:
                return False
        return True

    def builtin_jinja_plugin(kind, name):
        namespace, _, _ = name.rpartition(".")
        return namespace in ("", "ansible.builtin", "ansible.legacy") and builtin_jinja_path(kind)

    reads = {}
    for source in sources:
        paths = set()
        dependencies = _gather_timeout_dependencies(
            source, variables, _GATHER_STRING_METHODS, selector=True, paths=paths, vars_lookup_allowed=builtin_lookup)
        if dependencies is None or _vars_filename_controller_requirements(
                source, dependencies, paths=paths, jinja_plugin_allowed=builtin_jinja_plugin)[0]:
            return None
        for name, path in paths:
            reads.setdefault(name, []).append(path)
    if _core_version() >= (2, 19):
        return variables
    # Older Core eagerly renders every member of a referenced container.
    # Preserve its shape while omitting values outside the selector's reads.
    return {name: _project_include_input(variables[name], paths)
            for name, paths in reads.items() if name in variables}


def _project_include_input(value, paths):
    if not paths:
        return None
    if () in paths:
        return value
    if isinstance(value, dict):
        return {key: _project_include_input(item, [path[1:] for path in paths if path[0] == key])
                for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        result = [_project_include_input(item, [path[1:] for path in paths if path[0] in (i, i - len(value))])
                  for i, item in enumerate(value)]
        return tuple(result) if isinstance(value, tuple) else result
    return value


def _template_include_value(task, value, includes, *, runtime_portable=False, portable=False):
    from ansible.constants import DEFAULT_HASH_BEHAVIOUR
    from ansible.vars.reserved import is_reserved_name
    from .runtime import _clear_vars_file_blocks, _vars_file_reads_blocked

    variables, higher_layers = _include_template_variables(task, includes)
    extra_vars = higher_layers[-1]
    # Higher mappings can inherit keys from vars_files when hashes are merged.
    higher_names = set().union(*higher_layers)
    incomplete_scope = includes.incomplete or includes.unresolved_vars_file
    controller_vars_files = includes.controller_execution and _has_templated_vars_files(_play_of(task))
    replayed_names = higher_names if incomplete_scope else higher_names & includes.vars_file_writes
    vars_file_inputs = dict.fromkeys(replayed_names, frozenset())
    for layer in higher_layers:
        _clear_vars_file_blocks(vars_file_inputs, layer, DEFAULT_HASH_BEHAVIOUR == "merge")
    include_paths = None

    def vars_file_can_change(name):
        nonlocal include_paths
        if name not in replayed_names:
            return True
        if name not in vars_file_inputs:
            return False
        if include_paths is None:
            paths, unknown_lookup = set(), set()
            dependencies = _gather_timeout_dependencies(
                value, variables, selector=True, allow_controller=True,
                paths=paths, unknown_lookup=unknown_lookup, retain_mutable=True)
            include_paths = paths if dependencies is not None and not unknown_lookup else ()
        reads = [path for key, path in include_paths if key == name]
        for path in reads or [()]:
            if None in path:
                projection = path[:path.index(None)]
                for layer in higher_layers:
                    item = layer.get(name)
                    for member in projection:
                        item = item.get(member) if isinstance(item, dict) else None
                    if isinstance(item, dict) and (path[-1] == "defined" or item):
                        # A higher mapping guarantees presence, and a nonempty
                        # one stays truthy even when it inherits other keys.
                        break
                else:
                    if _vars_file_reads_blocked(vars_file_inputs, [(name, projection)]):
                        return True
            elif _vars_file_reads_blocked(vars_file_inputs, [(name, path)]):
                return True
        return False

    loop_names = set()
    parent = task
    while parent is not None:
        if getattr(parent, "loop", None) is not None:
            loop_names.update(_loop_binding_names(
                _loop_var(parent), _index_var(parent),
                getattr(getattr(parent, "loop_control", None), "extended", False),
            ))
        parent = _include_parent(parent)

    def is_runtime(name):
        if name in loop_names or variables.get(name) is _UNRESOLVED_INCLUDE_VALUE:
            return True
        if ((name == "vars" and includes.controller_execution and incomplete_scope)
                or (name in ("vars", "hostvars") and controller_vars_files)):
            return True
        if ((incomplete_scope or name in includes.vars_file_writes)
                and (controller_vars_files or (name not in _MAGIC_VAR_NAMES and not is_reserved_name(name)))
                and vars_file_can_change(name)):
            return True
        if not (_can_write_var(includes.runtime_writes, name) or _can_write_var(includes.variant_writes, name)):
            return False
        # A scalar extra var replaces any runtime value. A mapping under
        # hash_behaviour=merge can still inherit keys from a runtime write.
        return name not in extra_vars or (
            DEFAULT_HASH_BEHAVIOUR == "merge" and isinstance(extra_vars[name], dict)
        )

    if _depends_on_vars(value, variables, is_runtime, allow_plugins=not controller_vars_files,
                        defer_unknown_lookups=controller_vars_files):
        return _UNRESOLVED_INCLUDE_VALUE
    if runtime_portable or includes.compile_selected_vars is None or portable:
        from .runtime import _selector_template_sources

        sources = [source for source, _, _ in _selector_template_sources(_tag_untrusted(value))]
        variables = _portable_include_scope(task, sources, variables)
        if variables is None:
            return _UNRESOLVED_INCLUDE_VALUE
    try:
        from ansible.template import Templar
        try:
            templar = Templar(loader=task._loader, variables=variables)
        except TypeError:
            templar = Templar(loader=task._loader)
            templar.available_variables = variables
        return templar.template(value, fail_on_undefined=True)
    except Exception:
        return _UNRESOLVED_INCLUDE_VALUE


def _native_include_values(value):
    if isinstance(value, dict):
        if set(value) == {"__ansiroll_unsafe__"}:
            from ansible.utils.unsafe_proxy import wrap_var

            return wrap_var(value["__ansiroll_unsafe__"])
        return {key: _native_include_values(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_native_include_values(item) for item in value]
    if isinstance(value, tuple):
        return tuple(_native_include_values(item) for item in value)
    return value


def _is_literal_include_template(value):
    from jinja2 import Environment, nodes, TemplateSyntaxError

    try:
        body = Environment().parse(value).body
    except TemplateSyntaxError:
        return False
    return all(isinstance(output, nodes.Output) and all(
        isinstance(part, (nodes.TemplateData, nodes.Const)) for part in output.nodes
    ) for output in body)


def _convert_include_role(task, actions, basedir, only_tags, skip_tags, includes):
    """Expand a static-name include_role at compile time."""
    args = task.args or {}
    name = args.get("name") or args.get("_raw_params")
    if not isinstance(name, str) or "{{" in name:
        return None
    from_files = {}
    for opt in ("tasks", "defaults", "vars", "handlers"):
        v = args.get(opt + "_from")
        if v:
            from_files[opt] = v
    try:
        from ansible.playbook.role.include import RoleInclude
        from ansible.playbook.role import Role
        play = _play_of(task)
        parent_role = getattr(task, "_role", None)
        # Resolve the role exactly like IncludeRole.get_block_list
        # (ansible/playbook/role_include.py): no current_role_path, so the
        # search is collections, <playbook dir>/roles, roles_path, playbook dir.
        ri = RoleInclude.load(
            name, play=play,
            variable_manager=task.get_variable_manager(), loader=task._loader,
            collection_list=getattr(task, "collections", None))
    except Exception:
        return None
    task._role_path = getattr(ri, "_role_path", None)
    apply_options = _include_apply_flags(task, ("check_mode", "become"), role=True)
    applied = args.get("apply") or {}
    render_apply = _core_version() >= (2, 19)
    key = ("role", task._role_path or name, tuple(sorted(from_files.items())),
           _is_handler(task), _include_search_context(task), _include_scope_key(task), repr(args.get("apply")),
           bool(apply_options))
    ref = _include_ref(key)
    if ref is None and _too_many_include_contexts(key):
        return _unresolved_recursive_include(task, actions, basedir)
    include_id = None
    tasks = []
    handlers = []
    if ref is None:
        try:
            roots = [os.path.realpath(basedir)]
            if task._role_path:
                roots.append(os.path.realpath(task._role_path))
            with _include_source_loader(task._loader, includes.compile_selected_vars is None, roots), _include_import_scope(task, includes):
                role = Role.load(ri, play, parent_role=parent_role,
                                 from_files=from_files or None, from_include=True)
            if _core_version() >= (2, 15):
                dep_chain = role.get_dep_chain()
                handler_dep_chain = dep_chain
            else:
                dep_chain = list(parent_role.get_parents()) + [parent_role] if parent_role else []
                # Through 2.14, IncludeRole passes the chain to tasks only.
                handler_dep_chain = None
            blocks = role.compile(play, dep_chain=dep_chain)
            handler_blocks = role.get_handler_blocks(play, dep_chain=handler_dep_chain) or []
            parent = task
            if args.get("apply"):
                include = task.copy()
                include.args = dict(args, apply=dict(args["apply"]))
                parent = include.build_parent_block()
            for block in blocks + handler_blocks:
                block._parent = parent
            _bind_include_apply_flags(parent, apply_options)
        except Exception:
            return None
        includes.record_writes(blocks + handler_blocks)
        nested_includes = _register_included(blocks + handler_blocks)
        if parent is not task and render_apply and parent.vars:
            parent._ansiroll_apply_filename_vars = (
                _compile_apply_filename_vars(task, parent.vars, includes, portable=True) if nested_includes else {})
        task._role_path = role._role_path
        role_roots = (id(parent),) if parent is not task else ()
        _INCLUDE_ROLE_PARENTS.update(dict.fromkeys(role_roots, task))
        include_id = _new_include_id()
        # Keep the guard while converting the role's tasks: that is where a
        # recursive include_role is reached.
        _INCLUDE_STACK[key] = include_id
        try:
            # Executing include_role appends the role's handlers to the play's
            # handlers (ansible/playbook/role_include.py IncludeRole.get_block_list).
            handlers = _convert_handlers(handler_blocks, actions, basedir, includes)
            if handlers and parent is not task and parent.vars and not render_apply:
                applied_vars = _tag_untrusted(dict(parent.vars))
                for handler in handlers:
                    handler["handler_block_vars"] = applied_vars
            if handlers and handler_dep_chain is None:
                # Through 2.14 the child handler has no dependency chain. It still
                # sees defaults from roles declared on the play via VariableManager.
                from ansible.utils.vars import combine_vars

                play_defaults = {}
                for play_role in play.get_roles():
                    play_defaults = combine_vars(play_defaults, play_role.get_default_vars())
                tagged_defaults = _tag_untrusted(play_defaults)
                for handler in handlers:
                    handler["role_defaults"] = combine_vars(tagged_defaults, handler.get("role_defaults") or {})
            tasks = [c for c in (_convert_node(b, actions, basedir, only_tags=only_tags,
                                               skip_tags=skip_tags, includes=includes)
                                 for b in blocks) if c]
            if parent is not task and parent.vars and tasks and not render_apply:
                tasks = [{"type": "block", "vars": _tag_untrusted(dict(parent.vars)), "block": tasks}]
        finally:
            _INCLUDE_STACK.pop(key, None)
            for root in role_roots:
                del _INCLUDE_ROLE_PARENTS[root]
    role_defaults, role_vars = _role_vars(task)
    node = _include_node(task, "include_role", name, basedir,
                         role_defaults, role_vars, tasks, include_id, ref, handlers)
    if "become" in apply_options.get("apply_flags", ()):
        search_path = _raw_search_path(task, basedir)
        loader_basedir = task._loader.get_basedir()
        if loader_basedir not in search_path:
            search_path.append(loader_basedir)
        node.update(search_dirs=_search_dirs(task, basedir, "files"),
                    search_path=search_path, role_magic=_role_magic(task))
    if render_apply and isinstance(applied, dict) and applied.get("vars"):
        node["apply_vars"] = _tag_untrusted(applied["vars"])
    node.update(apply_options)
    return node


def _play_of(task):
    obj = task
    while obj is not None:
        play = getattr(obj, "_play", None)
        if play is not None:
            return play
        obj = getattr(obj, "_parent", None)
    return None


def _register_included(blocks):
    from ansible.playbook.block import Block
    from ansible.playbook.task import Task
    from ansible.playbook.task_include import TaskInclude

    includes = []

    def walk(obj):
        if isinstance(obj, Block):
            for section in (obj.block, obj.rescue, obj.always):
                for sub in (section or []):
                    walk(sub)
        elif isinstance(obj, Task):
            INCLUDED_TASKS[obj._uuid] = obj
            if isinstance(obj, TaskInclude):
                includes.append(obj)

    for b in blocks:
        walk(b)
    return includes


def _matches_tags(task, only_tags=None, skip_tags=None, all_vars=None):
    if not only_tags and not skip_tags:
        return True
    from ansible import constants as C

    if task.action in C._ACTION_META:
        # Core 2.10 keeps all meta tasks; later cores keep implicit ones.
        # From 2.19.4 generated flushes have "always" and use normal tag rules.
        if (_core_version() < (2, 11)
                or (getattr(task, "implicit", False) and "always" not in task.tags)):
            return True
    try:
        return bool(task.evaluate_tags(only_tags or set(), skip_tags or set(), all_vars or {}))
    except Exception:
        return True


def _convert_task(task, actions, basedir, *, controller_execution=False, source_walk_cache=None):
    action = task.action

    if action in ("meta", "ansible.builtin.meta"):
        raw = ""
        if isinstance(task.args, dict):
            raw = str(task.args.get("_raw_params", ""))
        if "flush_handlers" in raw:
            return {"type": "task", "uuid": task._uuid, "name": "Flush handlers",
                    "action": "meta", "special": "meta_flush_handlers",
                    "when": _conditions(task.when)}
        if "clear_host_errors" in raw:
            return {"type": "task", "uuid": task._uuid, "name": "Clear host errors",
                    "action": "meta", "special": "meta_clear_host_errors",
                    "when": _conditions(task.when)}
        return None  # other meta actions are no-ops in v1

    role_defaults, role_vars = _role_vars(task)

    args = _clean_args(task.args)
    unarchive = action.rsplit(".", 1)[-1] == "unarchive"
    builtin_unarchive = unarchive and _is_builtin_unarchive(action)
    if builtin_unarchive and "copy" in args:
        literal_copy = _source_flag(args["copy"])
        if literal_copy is not None:
            args["copy"] = literal_copy
    if action.split(".")[-1] == "assert" and "that" in args:
        args["that"] = _conditions(args["that"])

    node = {
        "type": "task",
        "uuid": task._uuid,
        "name": task.name or action,
        "action": action,
        "args": args,
        "when": _conditions(task.when),
        "loop": _loop_of(task, basedir),
        "loop_var": _loop_var(task),
        "index_var": _tag_untrusted(_index_var(task, preserve_empty=True)),
        **_loop_control(task),
        "loop_label": _tag_untrusted(_loop_label(task)),
        "register": _register_of(task),
        "changed_when": _conditions(task.changed_when) or None,
        "failed_when": _conditions(task.failed_when) or None,
        "until": _conditions(getattr(task, "until", None)) or None,
        # None = unset: TaskExecutor applies the default (3 retries with
        # `until`; ansible-core < 2.16 bakes 3 into the field default).
        "retries": (None if getattr(task, "retries", None) is None
                    else _numeric_or_template(task.retries, int)),
        "delay": _numeric_or_template(getattr(task, "delay", 0), float),
        "environment": _as_list(getattr(task, "environment", None)) or None,
        "search_dirs": _search_dirs(task, basedir, "files"),
        "search_path": _raw_search_path(task, basedir),
        **_ignore_errors_keywords(task),
        **_execution_keyword(task, "no_log"),
        "ignore_unreachable": _boolean_or_template(getattr(task, "ignore_unreachable", False)),
        "async_val": int(getattr(task, "async_val", 0) or 0),
        "poll": int(getattr(task, "poll", 0) or 0),
        "run_once": getattr(task, "run_once", None),
        # None inherits the invocation's --check setting; explicit values
        # (including templates) override it for this task.
        **_execution_keyword(task, "check_mode"),
        **_execution_keyword(task, "diff"),
        "become": bool(task.become),
        **_execution_keyword(task, "become", node_key="become_override"),
        "become_user": getattr(task, "become_user", None),
        "vars": _tag_untrusted(dict(task.vars or {})),
        "role_defaults": _tag_untrusted(role_defaults),  # lowest precedence (below play vars)
        "role_vars": _tag_untrusted(role_vars),          # above play vars, below block/task vars
        "role_params": _tag_untrusted(_role_params(task)),  # above set_fact/register
        "role_magic": _role_magic(task),
        "notify": _tag_untrusted(task.notify),
        "special": _special_of(action),
    }
    if _is_handler(task):
        node.update(_handler_match(task, controller_execution=controller_execution))
    if unarchive:
        node["_builtin_unarchive"] = builtin_unarchive
    if node["async_val"] or action in ("async_status", "ansible.builtin.async_status",
                                       "ansible.legacy.async_status"):
        from ansible.plugins.loader import shell_loader

        node["async_options"] = {
            "version": _core_version(include_patch=True),
            "dir": shell_loader.get("sh").get_option("async_dir"),
        }
        if node["async_val"] and node["poll"] == 0:
            node["async_options"]["poll_before_timeout"] = _async_poll_before_timeout()
    accelerator = _classify_accelerator(action, node["args"], node.get("loop"))
    if accelerator:
        node["accelerator"] = accelerator
        options = _accelerator_options(action)
        if options:
            node["accelerator_options"] = options

    if action.split(".")[-1] in ("shell", "raw"):
        # `shell` (and `raw`, approximately) is the command module with shell
        # semantics enabled.
        node["args"].setdefault("_uses_shell", True)

    # Record delegation so the strategy can decide where to run it (controller vs
    # the target); the loader no longer forces a fallback for delegate_to.
    delegate = getattr(task, "delegate_to", None)
    node["delegate_to"] = str(delegate) if delegate else None
    node["delegate_facts"] = getattr(task, "delegate_facts", False)
    if delegate and action.rsplit(".", 1)[-1] == "set_fact":
        node["delegate_to"] = _tag_untrusted(delegate, template_syntax_only=True)
        node["delegate_facts"] = _boolean_or_template(node["delegate_facts"])

    if builtin_unarchive or (action in BAKED_ACTIONS and not unarchive):
        source_action = action.rsplit(".", 1)[-1]
        unknown_defaults = False
        argument_layers = []
        if source_action in ("copy", "unarchive"):
            explicit = set(node["args"])
            if "_variable_params" in explicit:
                argument_layers.append("_variable_params")
            if _contains_dynamic_value(node["args"].get("_raw_params")):
                argument_layers.append("_raw_params")
            unknown_defaults = _apply_file_source_defaults(task, source_action, node)
            if argument_layers:
                node["_file_source_argument_layers"] = argument_layers
                node["_file_source_inherited_args"] = sorted(node["args"].keys() - explicit)
                node["fallback"] = True
                node["fallback_reason"] = "templated file source arguments require controller selection"
        _bake_sources(node, task, basedir, controller_execution=controller_execution,
                      unknown_defaults=unknown_defaults or bool(argument_layers), source_walk_cache=source_walk_cache)
        decrypt = node["args"].get("decrypt", True)
        # With Vault secrets available, a live dynamic source may need decryption.
        # Let Core select the source on the controller in that case.
        live_copy = source_action == "copy" and (node.get("_baked_tree") or node.get("_baked_absolute_tree"))
        live_archive = node.pop("_baked_role_live_archive", False)
        live_source = controller_execution and (live_copy or live_archive) and task._loader._vault.secrets
        if (source_action in ("copy", "unarchive") and not node.get("_vault_plaintext")
                and (unknown_defaults or argument_layers or _contains_dynamic_value(decrypt)
                     or (_source_flag(decrypt) if source_action == "copy" else bool(decrypt)))
                and (live_source or any(isinstance(value, str) and value.startswith("$ANSIBLE_VAULT;")
                                        for value in (node.get("_baked") or {}).values()))):
            node["_deferred_vault_source"] = True
            node["_vault_source_inputs"] = [
                key for key in ("src", "remote_src", "copy", "decrypt", "content")
                if _contains_dynamic_value(args.get(key))
            ]
            if unknown_defaults:
                node["_vault_source_inputs"].append("module_defaults")
            node["_vault_source_inputs"].extend(argument_layers)
            node["fallback"] = True
            node["fallback_reason"] = "Vault source needs controller selection and decryption"
        if node["special"] is None:
            actions.add(action)
        else:
            # The runtime runs these like the copy action plugin: through the
            # official copy and file modules.
            actions.update(COPY_ACTION_MODULES)
            node.update(_copy_action_settings())
            if node["special"] == "copy" and (argument_layers or _remote_src(node["args"]) is not False):
                # remote_src copies run the copy module on the target, like the
                # copy action plugin's remote_src path.
                actions.add(action)
    elif action in CONTROLLER_COUPLED:
        node["fallback"] = True
        node["fallback_reason"] = "controller-coupled action %s" % action
    elif node["special"] is None:
        actions.add(action)
    if node["special"] == "set_fact":
        # Only top-level fact names from the authored argument mapping may
        # be templates. Preserve their trust before serialization strips tags.
        keys = [k for k in node["args"] if isinstance(k, str)
                and ("{{" in k or "{%" in k)]
        trusted_keys = [k for k in _tag_untrusted(keys) if isinstance(k, str)]
        if trusted_keys:
            node["set_fact_key_templates"] = trusted_keys
        if "_raw_params" in args:
            node["set_fact_raw_params_is_fact"] = _set_fact_raw_params_is_fact(task)
    if action.split(".")[-1] == "assert":
        node["args"] = {k: v if k == "that" else _tag_untrusted(v)
                        for k, v in node["args"].items()}
    else:
        node["args"] = _tag_untrusted(node["args"])
    node["loop"] = _tag_loop_values(task, node["loop"])
    return node


def _role_names(task):
    role = getattr(task, "_role", None)
    if role is None:
        return []
    names = []
    for fqcn in (False, True):
        try:
            name = role.get_name(include_role_fqcn=fqcn)
        except TypeError:
            name = role.get_name()
        if name not in names:
            names.append(name)
    return names


def _handler_match(task, *, controller_execution=False):
    """Names and ``listen`` topics a notification can match a handler by.

    Mirrors StrategyBase.search_handlers_by_notification: a handler matches
    its own name or its role-qualified name. Since 2.17,
    Handler._validate_listen also adds role-qualified topics.
    """
    roles = _role_names(task)
    names = []
    if task.name:
        names.append(str(task.name))
        names.extend("%s : %s" % (role, task.name) for role in roles)
    # ansible-core 2.17+ includes role-qualified aliases in task.listen.
    listen = list(dict.fromkeys(map(str, _as_list(getattr(task, "listen", None)))))
    match = {"handler_names": names, "listen": listen}
    if names and _is_templated(names[0]):
        if isinstance(_tag_untrusted(task.name, template_syntax_only=True), dict):
            match["handler_name_trusted"] = False
            return match
        play = _play_of(task)
        if controller_execution and _has_templated_vars_files(play):
            if _is_literal_include_template(names[0]):
                return match
            # Core resolves handler names in a hostless scope. That scope can
            # select a vars file whose values must stay on the controller.
            match["controller_handler_name"] = True
            return match
        # StrategyBase resolves handler names with play/task vars and no host.
        variables = task.get_variable_manager().get_vars(
            play=play, task=task, include_hostvars=False)
        variables.pop("vars", None)  # rebuilt after applying invocation vars
        variables.pop("omit", None)  # use the stable runtime omit token
        match["handler_name_vars"] = _tag_untrusted(variables)
    return match


def _contains_dynamic_value(value):
    if isinstance(value, str):
        return "{{" in value or "{%" in value
    if isinstance(value, dict):
        return any(_contains_dynamic_value(k) or _contains_dynamic_value(v)
                   for k, v in value.items())
    if isinstance(value, (list, tuple)):
        return any(_contains_dynamic_value(v) for v in value)
    return False


def _classify_accelerator(action, args, loop):
    name = str(action or "").split(".")[-1]
    if name not in ACCELERATED_ACTIONS:
        return None
    # ``warn`` was a command-module argument through ansible-base 2.10 and was
    # subsequently removed.  Accepting it in a newer compiled artifact would
    # hide the official module's unsupported-parameter failure.
    if (
            name in ("command", "shell")
            and "warn" in args
            and not _legacy_command_warn_supported()):
        return None
    # A loop by itself does not make literal arguments dynamic.  Only classify
    # per invocation when templating can actually change the capability set.
    if _contains_dynamic_value(args):
        return "dynamic"
    return "always" if can_accelerate(name, args, check_mode=False) else None


def _legacy_command_warn_supported():
    try:
        from ansible.release import __version__
        match = re.match(r"^(\d+)\.(\d+)", __version__)
        return bool(match and tuple(map(int, match.groups())) < (2, 11))
    except Exception:
        return False


def _core_version(include_patch=False):
    from ansible.release import __version__

    match = re.match(r"^(\d+)\.(\d+)(?:\.(\d+))?", __version__)
    version = tuple(int(part or "0") for part in match.groups()) if match else (0, 0, 0)
    return version if include_patch else version[:2]


@lru_cache(maxsize=1)
def _async_poll_before_timeout():
    # The watchdog loop differs across patch releases (e.g. 2.20.0 and
    # 2.20.11). Bake the installed wrapper's behavior into the agent.
    source = pkgutil.get_data("ansible", "modules/async_wrapper.py")
    return b"step = remaining / 2" in (source or b"")


def _accelerator_options(action):
    name = str(action or "").split(".")[-1]
    try:
        full_version = _core_version(include_patch=True)
        version = full_version[:2]
        options = {}
        # AnsibleModule._check_locale started selecting a UTF-8 fallback in 2.12.
        if (2, 10) <= version < (2, 12):
            options["legacy_locale"] = True
        if name == "stat" and version >= (2, 21):
            options["disk_usage_bytes"] = True
        elif name in ("command", "shell"):
            if version < (2, 12):
                options["check_always_skipped"] = True
            if version < (2, 11):
                options["omit_exec_error_output"] = True
            if version < (2, 19):
                options["chdir_error_detail"] = True
                options["exec_error_detail"] = True
            if version >= (2, 14):
                options["check_skip_unchanged"] = True
            if version >= (2, 21):
                options["verbose_nonzero"] = True
        elif name == "find" and version >= (2, 12):
            options["all_paths_examined"] = True
            options["structured_skipped_paths"] = True
            if version >= (2, 21):
                options["disk_usage_bytes"] = True
            if version >= (2, 19):
                options["typed_warnings"] = True
        elif name == "slurp":
            if version < (2, 19):
                options["lowercase_not_found"] = True
            else:
                options["typed_exceptions"] = True
        elif name == "apt":
            if version >= (2, 12):
                options["parsable_locale"] = True
            if version >= (2, 18):
                options["language_locale"] = True
        elif name == "blockinfile":
            if version < (2, 17):
                options["chmod_before_chown"] = True
            if version >= (2, 20):
                options["text_mode"] = True
        # Older file modules returned only dest for a touch in check mode.
        elif name == "file" and (
                full_version < (2, 13, 8) or (2, 14, 0) <= full_version < (2, 14, 2)):
            options["omit_touch_check_changed"] = True
        elif name == "replace":
            if version < (2, 17):
                options["chmod_before_chown"] = True
            if version < (2, 20):
                options["binary_io"] = True
            if version < (2, 13):
                options["omit_result_rc"] = True
        elif name == "user":
            if full_version >= (2, 18, 9):
                options["home_mode"] = True
            if version >= (2, 21):
                options["result_memberships"] = True
                options["placeholder_homes"] = True
        elif name in ("systemd", "systemd_service") and version >= (2, 14):
            options["modern_is_enabled"] = True
        return options or None
    except Exception:
        pass
    return None


def _copy_action_settings():
    """Controller-side copy action settings from the compiling ansible-core."""
    from ansible.release import __version__

    settings = {}
    version = tuple(map(int, __version__.split(".")[:2]))
    # 2.17 switched to hidden temporary names and kept the suffix for validate.
    if version < (2, 17):
        settings["_copy_legacy_stage"] = True
    # 2.16 started using the destination as the diff header for inline content.
    if version < (2, 16):
        settings["_copy_inline_diff_source"] = True
    try:
        from ansible.plugins.action.copy import REAL_FILE_ARGS
        settings["_copy_file_args"] = sorted(REAL_FILE_ARGS)
    except Exception:
        pass
    try:
        from ansible import constants as C
        settings["_max_diff_size"] = int(C.MAX_FILE_SIZE_FOR_DIFF)
    except Exception:
        pass
    return settings


def _special_of(action):
    name = action.split(".")[-1]
    if name in ("debug", "set_fact", "fail", "assert", "template", "copy"):
        return name
    return None


def _apply_file_source_defaults(task, action, node):
    """Lower source-affecting module defaults without running their templates."""
    from ansible.plugins.loader import action_loader, module_loader

    args = node["args"]
    layers = task.module_defaults or ()
    defaults = {}
    for layer in (layers,) if isinstance(layers, dict) else layers:
        defaults.update(layer)
    if not defaults:
        return False
    if _core_version() < (2, 12):
        # Legacy Core merges authored and redirected names in this order.
        names = []
        for name in getattr(task, "_ansible_internal_redirect_list", None) or (task.action,):
            if name == task.action and name.startswith("ansible.legacy."):
                names.append(name.rsplit(".", 1)[-1])
            names.append(name)
        entries = [defaults[name] for name in names if name in defaults]
    else:
        loaders = (action_loader, module_loader) if _core_version() >= (2, 19) else (module_loader, action_loader)
        resolved = None
        for loader in loaders:
            result = loader.find_plugin_with_context(task.action, collection_list=task.collections)
            if result.resolved:
                resolved = result.resolved_fqcn
                break
        if not resolved:
            # Without a known match, never bake plaintext based on a guessed alias.
            return True
        groups = (getattr(_play_of(task), "_action_groups", None) or {}).get(resolved, ())
        entries = [value for key, value in defaults.items() if key.startswith("group/") and key[6:] in groups]
        if resolved in defaults:
            entries.append(defaults[resolved])
    source_keys = {"decrypt", "remote_src", "src"}
    if action == "unarchive":
        source_keys.update(("copy", "creates"))
    else:
        source_keys.update(("content", "mode"))
    missing = source_keys - args.keys()
    if missing and any(not isinstance(entry, dict) for entry in entries):
        node["_file_source_defaults"] = _tag_untrusted(entries)
        node["_file_source_default_keys"] = sorted(missing)
        return True
    for entry in entries:
        if isinstance(entry, dict):
            args.update({key: entry[key] for key in missing & entry.keys()})
    return False


def _bake_sources(node, task, basedir, *, controller_execution=False, unknown_defaults=False,
                  source_walk_cache=None):
    """Bake controller-side src file(s) for template/copy/unarchive.

    Stores node['_baked'] = {rendered_src: text}. Resolves src using Ansible's
    role-aware search path (role templates/ and files/ dirs, task dir, playbook
    dir). Handles a literal-list loop whose src contains only `{{ item }}`. Falls
    back when src is dynamic in a way we cannot resolve, or the file is missing.
    """
    args = node.get("args") or {}
    src = args.get("src")
    if not src:
        return  # copy with `content:` -- nothing to bake, templated at runtime
    name = node.get("action", "").split(".")[-1]
    remote = _remote_src(args, unarchive=name == "unarchive") if name in ("copy", "unarchive") else False
    if remote is True:
        inherited = node.get("_file_source_inherited_args", ())
        if not inherited or _remote_src(
                {key: value for key, value in args.items() if key not in inherited},
                unarchive=name == "unarchive") is True:
            return  # src lives on the target; the module reads it there
        remote = None  # templated arguments can override inherited source flags

    subdir = "templates" if name == "template" else "files"
    newline = ""
    # Template exposes source metadata (template_fullpath, template_mtime, template_uid) and copy reads the source
    # mode for mode=preserve; otherwise it is left out, since mtimes would make compiles differ across checkouts.
    mode = args.get("mode")
    with_meta = name == "template" or (name == "copy" and (
        mode == "preserve" or _contains_dynamic_value(mode)
        or "mode" in node.get("_file_source_default_keys", ())
        or (node.get("_file_source_argument_layers") and (
            "mode" not in args or "mode" in node["_file_source_inherited_args"]))
    ))
    # playbook_dir is the controller's playbook directory, so it is known now. The runtime renders it to the
    # same path, which then matches the baked key.
    src = _PLAYBOOK_DIR_RE.sub(lambda _m: basedir, src)
    role_path = getattr(getattr(task, "_role", None), "_role_path", None)
    if role_path:
        src = _ROLE_PATH_RE.sub(lambda _m: role_path, src)

    decrypt = args.get("decrypt", True)
    decrypt_selected = (
        not unknown_defaults and name in ("copy", "unarchive") and remote is False and not _contains_dynamic_value(src)
        and not _contains_dynamic_value(decrypt) and args.get("content") is None
        and (_source_flag(decrypt) if name == "copy" else bool(decrypt))
    )
    loop = node.get("loop")
    item_sources = ([_ITEM_RE.sub(lambda _match: str(item), src) for item in loop]
                    if _JINJA_RE.search(src) and isinstance(loop, list) and _only_item(src) else None)
    live_archive = (controller_execution and name == "unarchive" and _contains_dynamic_value(src)
                    and "\0" not in src and task._loader._vault.secrets
                    and (unknown_defaults or _contains_dynamic_value(decrypt) or bool(decrypt)))
    archive_patterns = []
    if live_archive:
        loop_var = node.get("loop_var", "item")
        index_var = node.get("index_var") if loop is not None else None
        if isinstance(index_var, dict):
            index_var = index_var.get("__ansiroll_unsafe__", index_var)
        if index_var == "":
            index_var = None
        loop_names = (loop_var,) if index_var is None else (loop_var, index_var)
        # Unknown binding names could shadow variables in the source.
        if loop is None or all(isinstance(name, str) and name.isidentifier()
                               and name not in ("ansible_loop", "ansible_loop_var", "ansible_index_var")
                               for name in loop_names):
            literal_loop = (loop_var, loop) if isinstance(loop, list) and not _contains_dynamic_value(loop) else None
            parsed = _linked_role_source_patterns(
                src, allow_absolute=True, literal_loop=literal_loop, index_var=index_var)
            archive_patterns = [pattern for _, pattern in parsed[1]] if parsed else []
    live_archive = bool(archive_patterns)
    if live_archive:
        # A prior task can create an archive after baking has finished.
        node["_live_archive_source"] = True
        node["_live_archive_source_patterns"] = archive_patterns
        if not _JINJA_RE.search(src) or (item_sources is not None and "{%" in src):
            return  # A Jinja statement must select the complete path at runtime.

    candidates = []
    if _JINJA_RE.search(src):
        if item_sources is not None:
            candidates = item_sources
        elif _bake_absolute_tree(node, src, basedir, with_meta, newline=newline):
            return
        # Baked search trees are keyed relative to a search dir, so they can never match a src that renders to an
        # absolute path, which a leading Jinja dir (e.g. "{{ some_dir }}/x") may well do.
        elif (not (os.path.isabs(src) or _USES_PLAYBOOK_DIR_RE.search(src) or _starts_with_jinja_dir(src))
              and _bake_search_tree(node, task, basedir, subdir, src, source_walk_cache=source_walk_cache)):
            # src is dynamic (e.g. "services/{{ item.name }}.service.j2") and the loop is a runtime var; bake every
            # file it could resolve to.
            return
        elif remote is None or live_archive:
            return  # The source location will be resolved when the task runs.
        else:
            node["fallback"] = True
            node["fallback_reason"] = "dynamic baked src not resolvable at compile time: %s" % src
            return
    else:
        candidates.append(src)

    baked = {}
    meta = {}
    for rel in candidates:
        path = _find_needle(task, subdir, rel)
        if path is None:
            if remote is None or live_archive:
                continue  # The path may be on the target or created later on the controller.
            node["fallback"] = True
            node["fallback_reason"] = "baked src not found: %s" % rel
            if controller_execution and name == "unarchive" and not _is_templated(src):
                # Core checks the target's creates guard before finding the archive.
                node["_missing_literal_unarchive_source"] = True
            return
        source_is_plaintext = True
        try:
            # The loader opens the normalized path, while template metadata
            # and the copy destination basename still use the lookup path.
            read_path = task._loader.path_dwim(path) if role_path else path
            source_path = read_path
            opener = None
            normalized_stat = lookup_stat = None
            if read_path != path:
                # A non-strict realpath alone does not prove that the spelling resolves.
                normalized_stat = os.stat(read_path)
                resolved = os.path.realpath(read_path)
                different_target = resolved != os.path.realpath(path)
                if different_target:
                    roots = _role_source_roots(task, basedir)
                    leaf = os.path.basename(rel)
                    hidden_leaf = (leaf if leaf.startswith(".") and leaf not in (".", "..")
                                   and leaf == os.path.basename(read_path) == os.path.basename(resolved) else None)
                    if not (any(_visible_below(read_path, root, hidden_leaf=hidden_leaf) for root in roots)
                            and any(_visible_below(resolved, os.path.realpath(root), hidden_leaf=hidden_leaf)
                                    for root in roots)):
                        raise OSError("normalized source is outside the visible role and playbook roots")
                    if name == "template":
                        lookup_stat = os.stat(path)
                if different_target or _ROLE_DIRECTORY_SEARCH_FLAG is not None:
                    source_path = resolved
                    opener = partial(_open_role_source, opener=_open_linked_role_source)
            with _checked_role_source(source_path, opener=opener) as (fh, st):
                if normalized_stat is not None and not os.path.samestat(normalized_stat, st):
                    raise OSError("normalized source changed during lookup")
                raw = fh.read()
            if lookup_stat is not None and not os.path.samestat(lookup_stat, st):
                st = lookup_stat
        except (OSError, _RoleSourceLeaseError) as ex:
            baked[rel] = {"__ansiroll_source_error__": "cannot load source %r: %s" % (rel, ex)}
            continue
        if decrypt_selected and raw.startswith(b"$ANSIBLE_VAULT;"):
            if controller_execution:
                node["_deferred_vault_source"] = True
                node["fallback"] = True
                node["fallback_reason"] = "Vault source needs per-host controller decryption"
                return
            from ansible.errors import AnsibleError
            try:
                raw, source_is_plaintext = task._loader._decrypt_if_vault_data(raw)
                if not source_is_plaintext:
                    node["_vault_plaintext"] = True
            except AnsibleError as ex:
                # Match normal task gating for a source whose key is missing
                # or incorrect. The failing payload needs no embedded bytes.
                baked[rel] = {"__ansiroll_source_error__": "cannot load source %r: %s" % (rel, ex)}
                continue
        baked[rel] = raw.decode("utf-8", "surrogateescape")
        if not with_meta:
            continue
        meta[rel] = {"fullpath": path if role_path and name == "template" else os.path.abspath(path),
                     "mtime": st.st_mtime, "uid": st.st_uid,
                     # Vault's temporary plaintext source is owner-only.
                     "mode": stat.S_IMODE(st.st_mode) if source_is_plaintext else 0o600}
    node["_baked"] = baked
    if meta:
        node["_baked_meta"] = meta


def _is_builtin_unarchive(action):
    path, resolved = find_module(action)
    if resolved == "ansible.builtin.unarchive":
        return True
    if path and action in ("unarchive", "ansible.legacy.unarchive"):
        # Core 2.10 can report the requested alias as the resolved name.
        builtin, _ = find_module("ansible.builtin.unarchive")
        return bool(builtin and os.path.realpath(path) == os.path.realpath(builtin))
    return False


def _remote_src(args, *, unarchive=False):
    """Whether compilation can skip reading the source, or None until templated."""
    remote_src = _source_flag(args.get("remote_src", False))
    if not unarchive or "copy" not in args:
        return remote_src

    copy = _source_flag(args["copy"])
    if "remote_src" not in args:
        return None if copy is None else not copy

    # Both fixed options fail validation. If a templated option is omitted,
    # the other option may still guarantee the archive lives on the target.
    return True if copy is False or remote_src is True or (copy is not None and remote_src is not None) else None


def _source_flag(value):
    from ansible.parsing import vault
    from .runtime import _ansible_boolean

    try:
        if isinstance(value, getattr(vault, "EncryptedString", ())) or getattr(value, "__ENCRYPTED__", False):
            value = str(value)
        if _contains_dynamic_value(value) and isinstance(_tag_untrusted(value, template_syntax_only=True), str):
            from jinja2 import Environment, nodes

            parsed = Environment().parse(value).body
            if (len(parsed) == 1 and isinstance(parsed[0], nodes.Output) and len(parsed[0].nodes) == 1
                    and isinstance(parsed[0].nodes[0], nodes.Const) and isinstance(parsed[0].nodes[0].value, bool)):
                return parsed[0].nodes[0].value
            return None
        if isinstance(value, (dict, list, tuple)):
            return None
        return _ansible_boolean(value)
    except Exception:
        return None


def _find_needle(task, subdir, rel):
    """ActionBase._find_needle: the controller-side file a copy/template src
    names, or None when it is missing or not a regular file."""
    path = _find_role_source_path(task, subdir, rel)
    return path if path and os.path.isfile(path) else None


def _find_role_source_path(task, subdir, rel):
    """Keep Ansible's first lookup result even when it is currently nonregular."""
    try:
        path = task._loader.path_dwim_relative_stack(
            task.get_search_path(), subdir, rel)
    except Exception:
        return None
    return path


class _RoleSourceLeaseError(ValueError):
    pass


def _open_role_source(path, *, opener=None):
    for attempt in range(5):
        try:
            if opener is not None:
                return opener(path)
            return os.open(path, os.O_RDONLY | os.O_NONBLOCK)
        except OSError as ex:
            if ex.errno not in (errno.EAGAIN, errno.EWOULDBLOCK):
                raise
            if attempt == 4:
                raise _RoleSourceLeaseError("cannot bake role source %r while a write lease is active" % path) from ex
            time.sleep(0.05)


class _NonregularRoleSource(OSError):
    def __init__(self, path, mode):
        super().__init__("source %r is not a regular file" % path)
        self.mode = mode


@contextmanager
def _checked_role_source(path, *, opener=None):
    """Read only a regular file and take metadata from the same descriptor."""
    try:
        fd = (opener or _open_role_source)(path)
    except OSError as ex:
        # Some special files fail open before the descriptor can be checked.
        if ex.errno in (errno.ENXIO, errno.EACCES):
            mode = os.stat(path).st_mode
            if not stat.S_ISREG(mode):
                raise _NonregularRoleSource(path, mode) from ex
        raise
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise _NonregularRoleSource(path, info.st_mode)
        with os.fdopen(fd, "rb", closefd=False) as source:
            yield source, info
    finally:
        os.close(fd)


def _bake_absolute_tree(node, src, basedir, with_meta, *, newline=None):
    """Bake the playbook-dir files an absolute dynamic src can name, keyed by their absolute paths with repeated
    separators collapsed (as the runtime looks them up). Each {{ ... }} matches any run of characters, "/" included,
    below the src's static directory, so "{{ playbook_dir }}/templates/{{ item }}.j2" bakes nested .j2 files too.

    The static directory must lie strictly below the playbook dir: "{{ playbook_dir }}/{{ item }}" would otherwise
    embed vault files, inventories and keys. Hidden entries (.git, vault password files), on the lexical or the
    resolved path, and anything resolving outside the playbook dir are never baked."""
    src = re.sub(r"/+", "/", src)
    if not os.path.isabs(src):
        return False
    tree_dir = os.path.dirname(_JINJA_RE.split(src, 1)[0])
    if not os.path.isdir(tree_dir) or not _visible_below(tree_dir, basedir):
        return False
    tree_root = os.path.realpath(tree_dir)
    root = os.path.realpath(basedir)
    if not _visible_below(tree_root, root):
        return False
    tree_info = None
    if _ROLE_DIRECTORY_SEARCH_FLAG is None:
        # os.walk already reads the fixed tree directory. Open contained
        # candidates from its canonical path if ancestors are only searchable.
        # The original spelling must still identify the opened directory.
        try:
            tree_info = os.stat(tree_dir)
        except OSError:
            return False
    pattern = re.compile(".*".join(re.escape(part) for part in _JINJA_RE.split(src)) + r"\Z", re.S)
    baked = {}
    meta = {}
    size = 0
    for walk_root, dirs, files in os.walk(tree_dir, followlinks=True):
        real_root = os.path.realpath(walk_root)
        if not _visible_below(real_root, root):
            dirs[:] = []
            continue
        # A link back to this directory or an ancestor would loop forever.
        dirs[:] = sorted(
            d for d in dirs if not d.startswith(".")
            and not os.path.join(real_root, "").startswith(os.path.join(os.path.realpath(os.path.join(walk_root, d)), "")))
        for fn in sorted(files):
            path = os.path.join(walk_root, fn)
            if fn.startswith(".") or not pattern.match(path) or not os.path.isfile(path):
                continue
            resolved = os.path.realpath(path)
            if not _visible_below(resolved, root):
                continue
            try:
                opener = _open_linked_role_source
                selected = None
                if tree_info is not None:
                    # Match the candidate selected through the authored path.
                    selected = os.stat(path)
                    if _visible_below(resolved, tree_root):
                        anchor, anchor_info = tree_root, tree_info
                    else:
                        # The link stays inside the playbook root, but its
                        # target is reached through a different directory.
                        anchor = os.path.dirname(resolved)
                        anchor_info = os.stat(anchor, follow_symlinks=False)
                    opener = partial(_open_portable_absolute_tree_source, authored=path, selected=selected,
                                     root=root, anchor=anchor, anchor_info=anchor_info)
                with _checked_role_source(resolved, opener=opener) as (fh, st):
                    if selected is not None and not os.path.samestat(selected, st):
                        raise OSError("source changed during lookup")
                    remaining = _ABSOLUTE_TREE_LIMIT - size
                    if st.st_size > remaining:
                        return False
                    raw = fh.read(remaining + 1)
            except (FileNotFoundError, NotADirectoryError):
                continue
            except (OSError, _RoleSourceLeaseError) as ex:
                baked[path] = {"__ansiroll_source_error__": "cannot load source %r: %s" % (path, ex)}
                continue
            size += len(raw)
            if size > _ABSOLUTE_TREE_LIMIT:
                return False
            payload = raw.decode("utf-8", "surrogateescape")
            baked[path] = payload.replace("\r\n", "\n").replace("\r", "\n") if newline is None else payload
            if with_meta:
                meta[path] = {"fullpath": os.path.abspath(path), "mtime": st.st_mtime, "uid": st.st_uid,
                              "mode": stat.S_IMODE(st.st_mode)}
    if not baked:
        return False
    node["_baked"] = baked
    node["_baked_absolute_tree"] = True
    if meta:
        node["_baked_meta"] = meta
    return True


def _visible_below(path, root, *, hidden_leaf=None):
    """Whether path lies strictly below root with only an explicitly allowed hidden leaf."""
    rel = os.path.relpath(path, root)
    parts = rel.split(os.sep)
    if parts[-1] == hidden_leaf:
        parts.pop()
    return rel != "." and not any(part.startswith(".") for part in parts)


def _starts_with_jinja_dir(src):
    return _literal_head(src) == "" and "/" in _JINJA_RE.sub("", src)


def _literal_head(src):
    m = _JINJA_RE.search(src)
    return src[:m.start()] if m else src


def _literal_role_source_edges(src):
    from jinja2 import Environment, TemplateSyntaxError, nodes

    from .runtime import _bare_template_expression

    if _bare_template_expression(src) is not None:
        return "", ""
    try:
        body = Environment(keep_trailing_newline=True).parse(src).body
    except TemplateSyntaxError:
        return "", ""
    head = tail = ""
    if body and isinstance(body[0], nodes.Output):
        output = body[0].nodes
        if output and isinstance(output[0], nodes.TemplateData):
            head = output[0].data
    if body and isinstance(body[-1], nodes.Output):
        output = body[-1].nodes
        if output and isinstance(output[-1], nodes.TemplateData):
            tail = output[-1].data
    return head, tail


def _role_source_layout(base, walk):
    """Record directory traversal for a role search root."""
    real_base = os.path.realpath(base)
    directories, aliases = set(), {}
    for root, dirs, _ in walk:
        directory = os.path.relpath(root, base)
        while directory not in directories:
            directories.add(directory)
            path = os.path.join(base, directory)
            if directory != "." and os.path.islink(path):
                aliases[directory] = os.path.relpath(os.path.realpath(path), real_base)
            directory = os.path.dirname(directory) or "."
        for name in dirs:
            path = os.path.join(root, name)
            if os.path.islink(path):
                aliases[os.path.relpath(path, base)] = os.path.relpath(os.path.realpath(path), real_base)
    return directories, aliases


def _role_prefix_parent_walk(base, prefix, literal_tail):
    """List the fixed suffix at literal-prefix ancestors it can reach."""
    prefix = os.path.normpath(prefix)
    if prefix == ".":
        return
    suffix = os.path.normpath(os.path.join(*literal_tail)).split(os.sep) if literal_tail else []
    parents = 0
    while parents < len(suffix) and suffix[parents] == "..":
        parents += 1
    if parents == len(suffix):
        return
    for _ in range(parents):
        if not prefix:
            break
        prefix = os.path.dirname(prefix)
        directory, name = os.path.split(os.path.join(base, prefix, *suffix[parents:]))
        if os.path.isdir(directory):
            yield directory, [], [name]


def _role_source_mode(path):
    try:
        return os.stat(path).st_mode
    except OSError:
        return None


def _visible_role_directory(path, cache, *, include_hidden_files=False):
    key = ("linked-directory", path, include_hidden_files)
    if key in cache:
        return cache[key]
    directories, links, files, hidden_dirs = [], set(), [], {}
    try:
        with os.scandir(path) as entries:
            for entry in entries:
                try:
                    is_directory = entry.is_dir()
                except OSError:
                    is_directory = False
                if entry.name.startswith("."):
                    if is_directory:
                        hidden_dirs[entry.name] = entry.is_symlink()
                    elif include_hidden_files:
                        files.append(entry.name)
                    continue
                if is_directory:
                    directories.append(entry.name)
                    if entry.is_symlink():
                        links.add(entry.name)
                else:
                    files.append(entry.name)
    except OSError:
        return None
    result = sorted(directories), links, files, hidden_dirs
    cache[key] = result
    return result


def _role_linked_traversal_walk(base, directories, aliases, visible_roots, walked, cache, *, omitted_dirs=None):
    """Add physical directories reached by visible links under declared roots."""
    real_base = os.path.realpath(base)
    boundaries = set()

    def targets(entries):
        for path, target in entries.items():
            if not any(_visible_below(os.path.join(real_base, path), root) for root in visible_roots):
                continue
            # A raw lookup can walk above a link target and down a sibling
            # directory. Stop at the search base or an outer declared root.
            start = os.path.normpath(os.path.join(real_base, target))
            if not any(_visible_below(start, root) for root in visible_roots):
                continue
            while start != real_base:
                parent = os.path.dirname(start)
                if parent == real_base or parent in visible_roots:
                    # Parent traversal can enter any visible sibling of the
                    # link target, including a name supplied by a variable.
                    if parent not in boundaries:
                        boundaries.add(parent)
                        listing = _visible_role_directory(parent, cache)
                        if omitted_dirs is not None and listing:
                            omitted_dirs.update((os.path.relpath(os.path.join(parent, name), real_base), linked)
                                                for name, linked in listing[3].items())
                        for name in listing[0] if listing else ():
                            yield os.path.relpath(os.path.join(parent, name), real_base)
                    break
                if not any(_visible_below(parent, root) for root in visible_roots):
                    break
                start = parent
            yield os.path.relpath(start, real_base)

    visited = set(walked)
    scheduled = set(targets(aliases)) - visited
    pending = sorted(scheduled)
    for target in pending:
        if target in visited:
            continue
        start = os.path.join(base, target)
        if not any(_visible_below(os.path.realpath(start), root) for root in visible_roots):
            continue
        walk, pending_dirs = [], [start]
        while pending_dirs:
            root = pending_dirs.pop()
            relative = os.path.relpath(root, base)
            if relative in visited:
                continue
            visited.add(relative)
            listing = _visible_role_directory(os.path.normpath(root), cache)
            if listing is None:
                continue
            names, links, files, hidden_dirs = listing
            if omitted_dirs is not None:
                omitted_dirs.update((os.path.normpath(os.path.join(relative, name)), linked)
                                    for name, linked in hidden_dirs.items())
            walk.append((root, names, files))
            pending_dirs.extend(os.path.join(root, name) for name in reversed(names) if name not in links)
        found_dirs, found_aliases = _role_source_layout(base, walk)
        new_targets = set(targets(found_aliases)) - visited - scheduled
        pending.extend(sorted(new_targets))
        scheduled.update(new_targets)
        directories.update(found_dirs)
        aliases.update(found_aliases)
        yield from walk


def _collect_role_traversal_entries(base, directory, names, blocked, files):
    for name in sorted(names):
        path = os.path.join(directory, name)
        rel = os.path.relpath(path, base)
        mode = _role_source_mode(path)
        if mode is None:
            continue
        if stat.S_ISREG(mode):
            files.setdefault(rel, None)
        else:
            blocked[rel] = stat.S_ISDIR(mode)


def _skipped_role_source_layout(base, visible_roots, cache):
    """Index a skipped search root once per play without opening source files."""
    key = (base, visible_roots)
    if key in cache:
        return cache[key]
    if base not in cache:
        entries = []
        omitted_hidden_dirs = {}
        for directory, names, filenames in os.walk(base):
            for name in names:
                if name.startswith("."):
                    path = os.path.join(directory, name)
                    omitted_hidden_dirs[os.path.relpath(path, base)] = os.path.islink(path)
            names[:] = sorted(name for name in names if not name.startswith("."))
            entries.append((directory, names, filenames))
        cache[base] = entries, _role_source_layout(base, entries), omitted_hidden_dirs
    entries, (ordinary_dirs, ordinary_aliases), omitted_hidden_dirs = cache[base]
    omitted_hidden_dirs = omitted_hidden_dirs.copy()
    directories, aliases = ordinary_dirs.copy(), ordinary_aliases.copy()
    walk = list(entries)
    walked = {os.path.relpath(directory, base) for directory, _, _ in walk}
    walk.extend(_role_linked_traversal_walk(
        base, directories, aliases, visible_roots, walked, cache, omitted_dirs=omitted_hidden_dirs))
    by_name = {}
    if aliases:
        for directory, names, files in walk:
            for name in names + files:
                by_name.setdefault(name, set()).add(directory)
    result = directories, aliases, by_name, omitted_hidden_dirs
    cache[key] = result
    return result


def _omitted_role_route_markers(base, omitted_dirs, wanted, visible_roots, cache, matches_source, matches_endpoint):
    """Record directory and endpoint existence without saving omitted names or payloads."""
    from .runtime import Runtime

    remaining = 4096 - len(omitted_dirs)
    if remaining < 0:
        return {Runtime._omitted_role_directory("", linked=True)}, set(), set(), {}
    real_base = os.path.realpath(base)
    pending = [(relative, os.path.normpath(os.path.join(real_base, relative)), linked, ())
               for relative, linked in sorted(omitted_dirs.items(), reverse=True)]
    markers, parents = set(), {}
    route_directories, endpoints = set(), set()
    dot_endpoints = {name for name in wanted if name.startswith(".")}
    while pending:
        relative, path, linked, link_targets = pending.pop()
        marker = Runtime._omitted_role_directory(relative)
        target = os.path.realpath(path)
        if linked:
            allowed = target not in link_targets and any(_visible_below(target, root) for root in visible_roots)
        else:
            allowed = target == path and any(os.path.commonpath((path, root)) == root for root in visible_roots)
        if not allowed:
            markers.add(marker + ":link")
            continue
        listing = _visible_role_directory(target, cache, include_hidden_files=bool(linked or link_targets))
        if listing is None:
            markers.add(marker + ":link")
            continue
        changes_parent = linked and os.path.dirname(target) != os.path.dirname(path)
        if linked:
            link_targets += (target,)
        directories, links, files, hidden_dirs = listing
        # Each queued directory already has capacity for one inspected or live marker.
        if len(directories) + len(hidden_dirs) > remaining:
            markers.add(marker + ":link")
            continue
        children = {name: name in links for name in directories}
        children.update(hidden_dirs)
        available_names = set(files).union(children)
        names = wanted.intersection(available_names) | dot_endpoints
        if link_targets:
            # A live-only endpoint might have no matching baked filename.
            names.update(name for name in available_names
                         if matches_source(os.path.join(relative, name), name, ()))
        # A changed parent needs both a marker and a physical alias.
        count = len(children) + len(names) + (2 if changes_parent else 0)
        if count > remaining:
            markers.add(marker + ":link")
            continue
        remaining -= count
        markers.add(marker)
        route_directories.add(relative)
        if changes_parent:
            markers.add(marker + ":parent")
            parents[marker + ":parent"] = os.path.dirname(target)
        pending.extend((os.path.join(relative, name), os.path.join(target, name), children[name], link_targets)
                       for name in sorted(children, reverse=True))
        for name in names:
            if _role_source_mode(os.path.join(target, name)) is not None:
                endpoint = os.path.join(relative, name)
                endpoints.add(endpoint)
                markers.add(Runtime._omitted_role_directory(endpoint) + ":entry")
    parent_markers, parent_aliases = _omitted_role_parent_routes(
        real_base, parents, visible_roots, cache, remaining, matches_endpoint)
    return markers | parent_markers, route_directories, endpoints, parent_aliases


def _omitted_role_parent_routes(base, parents, visible_roots, cache, remaining, matches_endpoint):
    """Snapshot physical parent routes using only hashed directory and entry names."""
    from collections import deque

    from .runtime import Runtime

    if not parents or not remaining:
        return set(), {}

    def allowed(path):
        return (os.path.commonpath((path, base)) == base
                and any(os.path.commonpath((path, root)) == root for root in visible_roots))

    def directory(path):
        return Runtime._omitted_role_directory(os.path.relpath(path, base)) + ":physical"

    pending = deque(sorted({path for path in parents.values() if allowed(path)}))
    visited = set(pending)
    aliases = {marker: directory(path) for marker, path in parents.items() if path in visited}
    markers = set()

    def add_route(marker, path):
        if not allowed(path):
            aliases[marker] = None
            return
        aliases[marker] = directory(path)
        if path not in visited:
            pending.append(path)
            visited.add(path)

    while pending and remaining:
        path = pending.popleft()
        if os.path.realpath(path) != path:
            continue
        listing = _visible_role_directory(path, cache, include_hidden_files=True)
        if listing is None:
            continue
        directories, links, files, hidden_dirs = listing
        # A physical directory and its parent alias each cost one entry. Its
        # children can each emit both a traversal alias and an endpoint marker.
        count = 2 + 2 * (len(directories) + len(hidden_dirs) + len(files))
        if count > remaining:
            continue
        remaining -= count
        current = directory(path)
        markers.add(current)
        add_route(current + ":parent", os.path.dirname(path))
        children = {name: name in links for name in directories}
        children.update(hidden_dirs)
        for name, linked in sorted(children.items()):
            entry = Runtime._omitted_role_directory(current + "/" + name)
            if matches_endpoint(name):
                markers.add(entry + ":entry")
            child = os.path.join(path, name)
            target = os.path.realpath(child)
            if (linked and any(_visible_below(target, root) for root in visible_roots)
                    or not linked and target == child):
                add_route(entry, target)
            else:
                aliases[entry] = None
        for name in files:
            child = os.path.join(path, name)
            linked = os.path.islink(child)
            endpoint = matches_endpoint(name)
            if not linked and not endpoint:
                continue
            entry = Runtime._omitted_role_directory(current + "/" + name)
            if linked:
                target = os.path.realpath(child)
                could_be_directory = True
                if allowed(target) and any(_visible_below(target, root) for root in visible_roots):
                    try:
                        could_be_directory = stat.S_ISDIR(os.stat(child).st_mode)
                    except (FileNotFoundError, NotADirectoryError):
                        # A dangling link inside the search root cannot shadow a later source.
                        continue
                    except OSError:
                        pass
                # A link not listed as a directory might be unresolved.
                if could_be_directory:
                    aliases[entry] = None
            if endpoint:
                markers.add(entry + ":entry")
    return markers, aliases


def _baked_role_source_metadata(path, info, inode_groups):
    metadata = {"fullpath": os.path.abspath(path), "mtime": info.st_mtime, "uid": info.st_uid,
                "mode": stat.S_IMODE(info.st_mode)}
    if inode_groups is not None:
        # Bundle only a per-role group number, never the controller's inode or device.
        inode = info.st_dev, info.st_ino
        metadata["inode_group"] = inode_groups.setdefault(inode, len(inode_groups))
    return metadata


def _role_traversal_template_metadata(base, names, blocked, files, inode_groups):
    metadata = {}
    for rel in sorted(blocked.keys() | files.keys()):
        if os.path.basename(rel) not in names:
            continue
        try:
            info = os.stat(os.path.join(base, rel))
        except OSError:
            continue
        metadata[rel] = {"mtime": info.st_mtime, "uid": info.st_uid, "mode": stat.S_IMODE(info.st_mode)}
        group = inode_groups.get((info.st_dev, info.st_ino))
        if group is not None:
            metadata[rel]["inode_group"] = group
    return metadata


def _role_source_children(directories, aliases):
    children = {}
    for path in (directories | aliases.keys()) - {"."}:
        parent, name = os.path.split(path)
        if name != "..":
            children.setdefault(parent or ".", {})[name] = aliases.get(path, path)
    return children


def _role_parent_dir(path):
    return (os.path.dirname(path) or ".") if path not in (None, ".") else None


def _role_parent_routes(directories, aliases):
    """Find physical destinations of directory walks canceled by parent steps."""
    from collections import deque

    children, parents = _role_source_children(directories, aliases), {}
    for parent, entries in children.items():
        for target in entries.values():
            parents.setdefault(target, set()).add(parent)

    # A child/parent pair leaves the normalized path unchanged. Only explore
    # nontrivial pairs and ancestors that can contain them.
    affected = {_role_parent_dir(path) for path, target in aliases.items()
                if target != "." and _role_parent_dir(path) != _role_parent_dir(target)}
    if all(path.count(os.sep) == target.count(os.sep) and target != "." for path, target in aliases.items()):
        # A depth-preserving walk can only end elsewhere if an alias leaves
        # the subtree of the starting directory.
        affected = {ancestor for path, target in aliases.items()
                    for ancestor in _role_directory_parents(path)
                    if ancestor != "." and not target.startswith(ancestor + os.sep)}
    else:
        pending = list(affected)
        while pending:
            for parent in parents.get(pending.pop(), ()):
                if parent not in affected:
                    affected.add(parent)
                    pending.append(parent)

    arrivals, seen, waiting, work = {}, {}, {}, deque()

    def add(start, end):
        if end not in seen.setdefault(start, set()):
            seen[start].add(end)
            arrivals.setdefault(start, []).append(end)
            work.append((start, end))

    def destinations(start):
        if start not in affected:
            yield start
            return
        add(start, start)
        index = 0
        while index < len(arrivals[start]) or work:
            if index < len(arrivals[start]):
                yield arrivals[start][index]
                index += 1
                continue
            origin, current = work.popleft()
            if current != ".":
                for outer in waiting.get(origin, ()):
                    add(outer, _role_parent_dir(current))
            for child in children.get(current, {}).values():
                if child not in affected:
                    parent = _role_parent_dir(child)
                    if parent is not None:
                        add(origin, parent)
                    continue
                waiters = waiting.setdefault(child, set())
                if origin in waiters:
                    continue
                waiters.add(origin)
                add(child, child)
                # A child may have been visited before this query needed it.
                for reached in tuple(arrivals[child]):
                    if reached != ".":
                        add(origin, _role_parent_dir(reached))
    return children, destinations


def _role_traversal_tail(literal_tail):
    normalized = os.path.normpath(os.sep.join(literal_tail)).split(os.sep) if literal_tail else []
    pops = 0
    while pops < len(normalized) and normalized[pops] == "..":
        pops += 1
    return pops, normalized[pops:]


def _role_route_endpoint(children, parent, tail):
    for part in tail[:-1]:
        if part == "..":
            parent = _role_parent_dir(parent)
        elif part not in ("", "."):
            parent = children.get(parent, {}).get(part)
        if parent is None:
            break
    return os.path.normpath(os.path.join(parent, tail[-1])) if parent is not None else None


def _role_traversal_matches(candidates, raw_paths, directories, aliases, literal_tail):
    """Yield normalized and raw paths that can come from the same lookup."""
    if not raw_paths:
        return

    children, destinations = _role_parent_routes(directories, aliases)
    pops, ending = _role_traversal_tail(literal_tail)
    raw_names = {os.path.basename(path) for path in raw_paths}

    for path in candidates:
        parts = path.split(os.sep)
        if parts[-1] not in raw_names or (ending and parts[-len(ending):] != ending):
            continue
        prefix = parts[:-(len(ending) or 1)]
        current = {"."}
        for component in prefix:
            current = {child for start in current for parent in destinations(start)
                       if (child := children.get(parent, {}).get(component))}
        # The fixed tail may pop directories supplied by the variable.
        for _ in range(pops):
            current = {child for start in current for parent in destinations(start)
                       for child in children.get(parent, {}).values()}
        tail = literal_tail or parts[-1:]
        endpoints = {_role_route_endpoint(children, parent, tail) for start in current for parent in destinations(start)}
        for match in endpoints & raw_paths:
            yield path, match


def _role_archive_needs_normalized_source(directories, aliases, blocked, files, raw_paths,
                                          source_head, basename_head, literal_tail):
    """Check whether a raw lookup winner can require a different, unbaked payload."""
    from collections import deque

    from .runtime import Runtime

    if not any(_role_parent_dir(path) != _role_parent_dir(target)
               and target != "." for path, target in aliases.items()):
        return False
    if not raw_paths:
        return False

    def resolve(path):
        directory = Runtime._baked_role_path(path.split(os.sep) + ["."], directories, aliases)
        return os.path.normpath(directory) if directory and directory != "\0live" else None

    raw_start = resolve(source_head)
    if raw_start is None:
        return False
    lexical_start = resolve(os.path.normpath(source_head))
    children, destinations = _role_parent_routes(directories, aliases)
    pops, ending = _role_traversal_tail(literal_tail)
    names = {}
    for relative in raw_paths:
        parent, name = os.path.split(relative)
        names.setdefault(parent or ".", set()).add(name)

    def missing(path):
        return path not in blocked and not files.get(path)

    initial = (lexical_start, raw_start, basename_head)
    pending, seen = deque([initial]), {initial}

    def schedule(normal, raw, head=""):
        state = normal, raw, head
        if raw is not None and state not in seen:
            if len(seen) >= 4096:
                return False
            pending.append(state)
            seen.add(state)
        return True

    while pending:
        normal, raw, head = pending.popleft()
        if head:
            # A fixed basename prefix must be consumed before a variable
            # directory can cancel itself with `..`.
            for name, child in children.get(raw, {}).items():
                if name.startswith(head):
                    if (not schedule(children.get(normal, {}).get(name), child)
                            or not all(schedule(normal, _role_parent_dir(moved)) for moved in destinations(child))):
                        return True  # The selected root's payload could not be proven baked.
            if not literal_tail and normal != raw and any(
                    name.startswith(head) and missing(_role_route_endpoint(children, normal, (name,)))
                    for name in names.get(raw, ())):
                return True
            continue
        reachable = set(destinations(raw))
        if literal_tail:
            # Initial parents in the suffix cancel variable components.
            tail_parents = reachable
            for _ in range(pops):
                tail_parents = {moved for parent in tail_parents for child in children.get(parent, {}).values()
                                for moved in destinations(child)}
            if (missing(_role_route_endpoint(children, normal, ending))
                    and any(_role_route_endpoint(children, parent, literal_tail) in raw_paths
                            for parent in tail_parents)):
                return True
        elif any(missing(_role_route_endpoint(children, normal, (name,)))
                 for parent in reachable - {normal} for name in names.get(parent, ())):
            return True
        for parent in reachable:
            for name, child in children.get(parent, {}).items():
                if not schedule(children.get(normal, {}).get(name), child):
                    return True
    return False


def _role_directory_parents(path):
    while path != ".":
        path = os.path.dirname(path) or "."
        yield path


def _linked_parent_payloads(base, visible_roots, source_head, literal_tail, patterns, entries, layout, action):
    """Yield linked payloads for concrete spellings of a literal-parent source."""
    from collections import deque

    from .runtime import Runtime

    if not entries or not patterns:
        return
    directories, aliases, blocked, files = layout
    resolve = Runtime._baked_role_path
    prefix_parts = source_head.split(os.sep)
    if any(part.startswith(".") and part not in (".", "..") for part in (*prefix_parts, *literal_tail)):
        return
    start = resolve([*prefix_parts, "."], directories, aliases)
    if start is None:
        return
    start = os.path.normpath(start)
    children = _role_source_children(directories, aliases)
    parent_in_tail = ".." in literal_tail
    names_by_dir = {}
    if not parent_in_tail:
        for rel in files.keys() | blocked.keys():
            directory, name = os.path.split(rel)
            names_by_dir.setdefault(directory or ".", []).append(name)
    pending = deque([(source_head, start, 0)])
    remaining_aliases = 4096
    while pending:
        spelling, directory, hops = pending.popleft()
        endings = [literal_tail] if parent_in_tail else [(name,) for name in sorted(names_by_dir.get(directory, ()))]
        for ending in endings:
            raw = os.path.join(spelling, *ending)
            parts = raw.split(os.sep)
            candidate = os.sep.join(part for part in parts if part not in ("", "."))
            if not any(_linked_role_source_matches(pattern, candidate) for _, pattern in patterns):
                continue
            traversed = resolve(parts, directories, aliases)
            if (traversed in files or traversed in blocked) and not (action == "copy" and blocked.get(traversed)):
                normalized = os.path.normpath(raw)
                selected = resolve(normalized.split(os.sep), directories, aliases)
                # A listed endpoint may itself be a symlink. Apply the same
                # visibility check as the linked payload walk before reading.
                if selected in entries and all(
                        any(_visible_below(os.path.realpath(os.path.join(base, rel)), root) for root in visible_roots)
                        for rel in (traversed, selected)):
                    yield normalized, selected
        for name, target in sorted(children.get(directory, {}).items()):
            if name.startswith("."):
                continue
            child_hops = hops
            if os.path.normpath(os.path.join(directory, name)) != target:
                if not remaining_aliases or hops >= 40:
                    continue
                remaining_aliases -= 1
                child_hops += 1
            pending.append((os.path.join(spelling, name), target, child_hops))


def _bake_search_tree(node, task, basedir, subdir, src, *, source_walk_cache=None):
    """Bake every file a dynamic role src could resolve to under the action's search dirs, keyed by path relative to
    its search dir; the first dir wins, as in _find_needle. Without a literal subdir in the src, only the templates/
    or files/ dirs are walked, since a whole role, task or playbook dir would bundle the entire playbook tree. A file
    that an unwalked, earlier dir would shadow is the controller's responsibility. Returns True if a source map was
    produced."""
    if getattr(task, "_role", None) is None:
        return False
    if source_walk_cache is None:
        source_walk_cache = {}
    prefix = _literal_head(src).rpartition("/")[0]
    if ".." in prefix.split("/"):
        if os.path.normpath(prefix).split("/")[0] == "..":
            return False
        # The runtime resolves ".." against the walked dirs, so walk what an unnarrowed src would.
        prefix = ""
    head, tail = _literal_role_source_edges(src)
    head_dir, _, basename_head = head.rpartition(os.sep)
    prefix_dir = os.path.normpath(prefix)
    if (basename_head in (".", "..") or ".." in head_dir.split(os.sep)
            or os.path.normpath(head_dir) != prefix_dir):
        basename_head = ""
    fixed_path = ""
    literal_tail = ()
    if os.sep in tail:
        trailing_components = tail.partition(os.sep)[2].split(os.sep)
        basename = trailing_components[-1]
        if basename not in ("", ".", ".."):
            # Extra separators are no-ops inside this relative suffix.
            literal_tail = tuple(part for part in trailing_components if part)
            # Parent traversal can change the starting directory, but the
            # literal components after the last ".." still constrain the path.
            start = max((index + 1 for index, part in enumerate(literal_tail) if part == ".."), default=0)
            suffix = os.sep.join(literal_tail[start:])
            fixed_path = os.sep + os.path.normpath(suffix).lstrip(os.sep)
    trees = []
    # Before 2.21 Ansible compared the byte path component to a text dirname.
    skip_repeated_subdir = _core_version() >= (2, 21)
    explicit_subdir = _literal_head(src).startswith(subdir + "/") and skip_repeated_subdir
    search_dirs = _search_dirs(task, basedir, subdir, tagged=True, explicit_subdir=explicit_subdir,
                               track_conditional=True)
    visible_roots = tuple(os.path.realpath(root) for root in _role_source_roots(task, basedir))
    literal_directories = set(literal_tail[:-1]) - {"", ".", ".."}
    source_head = head_dir or prefix_dir
    has_literal_parent = ".." in literal_tail or ".." in source_head.split(os.sep)
    parsed_parent_patterns = _linked_role_source_patterns(src, keep_parent=True) if has_literal_parent else None
    parent_patterns = parsed_parent_patterns[1] if parsed_parent_patterns else ()
    action = (node.get("action") or "").rsplit(".", 1)[-1]
    checked_dirs = set()
    linked_walks = []
    for base, is_subdir, *conditional in dict.fromkeys(search_dirs):
        walk = []
        walked = set()
        requires_basename_head = False
        if prefix or is_subdir:
            start = os.path.join(base, prefix)
            for root, dirs, files in os.walk(start):
                dirs.sort()
                if basename_head and root == start:
                    # Only a matching directory can let a rendered slash or
                    # parent traversal reach a file outside this basename prefix.
                    requires_basename_head = not any(name.startswith(basename_head) for name in dirs)
                if fixed_path:
                    files = [basename] if basename in files else []
                walk.append((root, dirs, files))
                walked.add(os.path.relpath(root, base))
            parent_walk = list(_role_prefix_parent_walk(base, prefix, literal_tail)) if walk else []
            checked_dirs.update((base, entry[0]) for entry in parent_walk)
            walk.extend(parent_walk)
        root_dirs, root_aliases = _role_source_layout(base, walk)
        # A directory link can leave the scanned prefix while remaining under
        # the same search root. Keep its physical route for parent traversal.
        linked_walks.append(list(_role_linked_traversal_walk(
            base, root_dirs, root_aliases, visible_roots, walked, source_walk_cache)))
        trees.append((base, is_subdir, walk, root_dirs, root_aliases, requires_basename_head,
                      bool(conditional and conditional[0] and skip_repeated_subdir)))
    suffix = fixed_path[1:].split(os.sep) if os.sep in fixed_path[1:] else ()

    def matches_source(relative, filename, alias_candidates):
        if fixed_path and not ((os.sep + relative).endswith(fixed_path) or relative in alias_candidates):
            return False
        return os.sep in tail or filename.endswith(tail)

    def matches_parent_endpoint(filename):
        # Parent traversal can change the physical prefix, while the basename still matches the expression.
        if fixed_path:
            return filename == basename
        return os.sep in tail or filename.endswith(tail)

    def matches_basename_head(relative):
        directory, name = os.path.split(relative)
        return os.path.normpath(directory) == prefix_dir and name.startswith(basename_head)

    baked, meta = {}, {}
    alternate_meta = {}
    claimed = set()
    skipped = {}
    omitted_routes = {}
    deferred_duplicates = {}
    blockers, shadowed, source_roots = {}, {}, []
    contents = {}
    inode_groups = {} if subdir == "templates" else None

    def bake_source(full, rel, root_index, alternate):
        _, _, root_blocks, root_files = source_roots[root_index]
        base = trees[root_index][0]
        claimed.add(rel)
        key = "\0%d\0%s" % (root_index, rel) if alternate else rel
        root_files[rel] = key
        if rel in blockers:
            shadowed.setdefault(rel, set()).add(root_index)
        try:
            path, opener = full, None
            if (base, os.path.dirname(full)) in checked_dirs:
                path = os.path.realpath(full)
                if not any(_visible_below(path, root) for root in visible_roots):
                    raise OSError("linked role source is excluded")
                opener = _open_linked_role_source
            with _checked_role_source(path, opener=opener) as (fh, st):
                identity = _role_source_identity(st)
                if identity not in contents:
                    contents[identity] = fh.read().decode("utf-8", "surrogateescape")
                baked[key] = contents[identity]
        except _NonregularRoleSource as ex:
            if not alternate:
                claimed.remove(rel)
            del root_files[rel]
            root_blocks[rel] = stat.S_ISDIR(ex.mode)
            blockers.setdefault(rel, set()).add(root_index)
            if rel in shadowed:
                shadowed[rel].discard(root_index)
            return
        except _RoleSourceLeaseError as ex:
            baked[key] = {"__ansiroll_source_error__": str(ex)}
            shadowed.setdefault(rel, set()).add(root_index)
            return
        except OSError as ex:
            if not isinstance(ex, (FileNotFoundError, NotADirectoryError)) and ex.errno != errno.ELOOP:
                baked[key] = {"__ansiroll_source_error__": str(ex)}
                shadowed.setdefault(rel, set()).add(root_index)
                return
            if not alternate:
                claimed.remove(rel)
                shadowed.pop(rel, None)
            elif rel in shadowed:
                shadowed[rel].discard(root_index)
            del root_files[rel]
            return
        (alternate_meta if alternate else meta)[key] = _baked_role_source_metadata(full, st, inode_groups)

    for base, is_subdir, walk, root_dirs, root_aliases, requires_basename_head, _ in trees:
        root_index = len(source_roots)
        # The blocker's flag records whether copy would recurse into it.
        root_blocks, root_files = {}, {}
        source_roots.append((root_dirs, root_aliases, root_blocks, root_files))
        if not prefix and not is_subdir:
            skipped[root_index] = base
            continue
        alias_candidates = set()
        if suffix and root_aliases:
            # The rendered prefix can reach any directory in this search root.
            # Follow the literal suffix with this root's aliases.
            reachable = root_dirs
            for component in suffix[:-1]:
                children = (os.path.normpath(os.path.join(directory, component)) for directory in reachable)
                reachable = {target for child in children if (target := root_aliases.get(child, child)) in root_dirs}
            alias_candidates = {os.path.normpath(os.path.join(directory, suffix[-1])) for directory in reachable}
        special_paths = set()
        # Canceling a sibling alias with ".." returns to the same parent.
        # A walked regular file can only differ from the traversed source
        # after a symlink changes the parent reached by "..".
        redirects_parent = any(os.path.dirname(path) != os.path.dirname(target)
                               for path, target in root_aliases.items())
        if redirects_parent and claimed:
            claimed_names = {os.path.basename(relative) for relative in claimed}
            # A traversed special file and its normalized payload have the
            # same basename, even when a symlink changes their parent path.
            for directory, _, files in walk:
                for filename in claimed_names.intersection(files):
                    path = os.path.join(directory, filename)
                    relative = os.path.relpath(path, base)
                    if matches_source(relative, filename, alias_candidates):
                        mode = _role_source_mode(path)
                        if mode is not None and not (stat.S_ISREG(mode) or stat.S_ISDIR(mode)):
                            special_paths.add(relative)
        traversal_duplicates = {relative for relative, _ in _role_traversal_matches(
            claimed, special_paths, root_dirs, root_aliases, literal_tail)}
        for root, dirs, files in walk:
            for dirname in dirs:
                path = os.path.join(root, dirname)
                mode = _role_source_mode(path)
                if mode is None:
                    continue
                if stat.S_ISREG(mode):
                    files.append(dirname)
                    continue
                relative = os.path.relpath(path, base)
                root_blocks[relative] = stat.S_ISDIR(mode)
                blockers.setdefault(relative, set()).add(root_index)
            for fn in sorted(files):
                full = os.path.join(root, fn)
                rel = os.path.relpath(full, base)
                if not matches_source(rel, fn, alias_candidates):
                    continue
                mode = _role_source_mode(full)
                if mode is None:
                    continue
                if requires_basename_head and not matches_basename_head(rel):
                    # A different root can still select this normalized name
                    # via traversal. Retain blockers without opening any payload.
                    if stat.S_ISREG(mode):
                        root_files.setdefault(rel, None)
                    else:
                        root_blocks[rel] = stat.S_ISDIR(mode)
                        blockers.setdefault(rel, set()).add(root_index)
                    continue
                if not stat.S_ISREG(mode):
                    root_blocks[rel] = stat.S_ISDIR(mode)
                    blockers.setdefault(rel, set()).add(root_index)
                    continue
                alternate = rel in claimed
                follows_skipped_source = any(
                    stat.S_ISREG(_role_source_mode(os.path.join(earlier_base, rel)) or 0)
                    for earlier_base in skipped.values()
                )
                if follows_skipped_source or (alternate and rel not in shadowed and rel not in traversal_duplicates):
                    # A traversal route can reach a later root even when the
                    # normalized name resolves in an earlier root.
                    claimed.add(rel)
                    root_files[rel] = None
                    deferred_duplicates.setdefault(rel, []).append((root_index, full, follows_skipped_source))
                    continue
                bake_source(full, rel, root_index, alternate)
    assets, metadata, direct, linked_payloads = _bake_linked_role_sources(
        task, basedir, subdir, src, meta, contents, inode_groups)
    wanted_paths = {rel for _, _, _, files in source_roots for rel in files}
    wanted_paths.update(os.path.normpath(spelling) for spelling, key in direct.items() if key in assets or key in baked)
    wanted = {os.path.basename(rel) for rel in wanted_paths}
    ancestor_names = wanted | ({basename} if fixed_path else set())
    linked_entries = []
    for root_index, ((base, _, walk, *_), linked_walk, (root_dirs, root_aliases, root_blocks, root_files)) in enumerate(
            zip(trees, linked_walks, source_roots)):
        before = set(root_files)
        for directory, names, filenames in linked_walk:
            matching = [name for name in names + filenames
                        if name in wanted or (name == basename if fixed_path else name.endswith(tail))]
            _collect_role_traversal_entries(base, directory, matching, root_blocks, root_files)
        if root_aliases:
            walked = {os.path.relpath(directory, base) for directory, _, _ in (*walk, *linked_walk)}
            # Probe ancestor entries before checking which linked payloads a
            # literal-parent pathname can actually reach.
            for relative in sorted(root_dirs - walked):
                _collect_role_traversal_entries(base, os.path.join(base, relative), ancestor_names,
                                                root_blocks, root_files)
        entries = root_files.keys() - before
        linked_entries.append(entries)
        linked_routes = list(_linked_parent_payloads(
            base, visible_roots, source_head, literal_tail, parent_patterns, entries,
            (root_dirs, root_aliases, root_blocks, root_files), action))
        wanted_paths.update(normalized for normalized, _ in linked_routes)
        for rel in sorted({selected for _, selected in linked_routes}):
            path = os.path.normpath(os.path.join(base, rel))
            checked_dirs.add((base, os.path.dirname(path)))
            bake_source(path, rel, root_index, alternate=True)
    wanted = {os.path.basename(rel) for rel in wanted_paths}
    for root_index, base in skipped.items():
        if not wanted:
            break
        root_dirs, root_aliases, root_blocks, root_files = source_roots[root_index]
        directories, aliases, by_name, omitted_hidden_dirs = _skipped_role_source_layout(
            base, visible_roots, source_walk_cache)
        matching_start = not basename_head or any(
            relative.startswith(basename_head) and os.sep not in relative
            for relative in directories | aliases.keys() | omitted_hidden_dirs.keys()
        )
        if not matching_start:
            # A fixed basename head with no matching initial directory can
            # only select an immediate file. No parent route can start here.
            relative_paths = {relative for relative in wanted_paths
                              if relative.startswith(basename_head) and os.sep not in relative}
        elif aliases:
            raw_paths = {os.path.relpath(os.path.join(directory, name), base) for name in wanted & by_name.keys()
                         for directory in by_name[name]}
            relative_paths = {raw for _, raw in _role_traversal_matches(
                wanted_paths, raw_paths, directories, aliases, literal_tail)}
        else:
            relative_paths = wanted_paths
        for relative in sorted(relative_paths):
            directory, name = os.path.split(relative)
            if (directory or ".") in directories:
                _collect_role_traversal_entries(base, os.path.join(base, directory), (name,), root_blocks, root_files)
        if matching_start and (root_blocks or root_files):
            root_dirs.update(directories)
            root_aliases.update(aliases)
        if matching_start and omitted_hidden_dirs:
            # Mark omitted directories without putting their names or
            # contents in the bundle. Keep the visible routes to them.
            markers, hidden_directories, endpoints, parent_aliases = _omitted_role_route_markers(
                base, omitted_hidden_dirs, wanted, visible_roots, source_walk_cache, matches_source,
                matches_parent_endpoint)
            if endpoints or any(marker.endswith((":link", ":parent")) for marker in markers):
                # A visible directory can be canceled before entering an omitted route.
                root_dirs.update(directories)
                root_aliases.update(aliases)
            else:
                hidden_parents = {parent for path in omitted_hidden_dirs for parent in _role_directory_parents(path)}
                root_dirs.update(hidden_parents - {"."})
                for path, target in aliases.items():
                    if target in hidden_parents:
                        root_aliases[path] = target
                        root_dirs.update(_role_directory_parents(path))
            root_dirs.update(markers)
            omitted_routes[root_index] = (markers, hidden_directories, endpoints, parent_aliases)
        for rel in (root_blocks.keys() | root_files.keys()) & claimed:
            later_roots = {index for index in range(root_index + 1, len(source_roots))
                           if rel in source_roots[index][3]}
            if later_roots:
                blockers.setdefault(rel, set()).add(root_index)
                shadowed.setdefault(rel, set()).update(later_roots)
    # A duplicate is needed when this root can satisfy a route unavailable
    # in earlier roots. Read those payloads only after the layout is known.
    directory_names = []
    if literal_directories:
        for index, (dirs, aliases, _, _) in enumerate(source_roots):
            _, hidden_directories, _, _ = omitted_routes.get(index, ((), (), (), {}))
            directory_names.append({os.path.basename(path) for path in dirs.union(aliases, hidden_directories)})

    def earlier_covers_role_route(relative, root_index, *, require_file):
        directories_here, aliases_here, blocks_here, files_here = source_roots[root_index]
        name = os.path.basename(relative)
        return any(
            (relative in files_before or (not require_file and relative in blocks_before))
            and (not trees[earlier_index][-1] or trees[root_index][-1])
            and directories_here <= directories_before
            and aliases_here == aliases_before
            and (not aliases_here or all(
                path in blocks_before or path in files_before
                for path in (*blocks_here, *files_here) if os.path.basename(path) == name
            ))
            for earlier_index, (directories_before, aliases_before, blocks_before, files_before)
            in enumerate(source_roots[:root_index])
        )

    pruned_duplicates = []
    for rel, candidates in deferred_duplicates.items():
        for root_index, full, follows_skipped_source in candidates:
            files_here = source_roots[root_index][3]
            if literal_directories and not literal_directories <= directory_names[root_index]:
                continue
            earlier_covers_route = earlier_covers_role_route(rel, root_index, require_file=follows_skipped_source)
            if not earlier_covers_route or (rel in shadowed and not follows_skipped_source):
                bake_source(full, rel, root_index, alternate=True)
            elif files_here.get(rel) is None:
                pruned_duplicates.append((files_here, rel))
    # An unreachable duplicate must not be treated as a live controller source.
    for files, rel in pruned_duplicates:
        files.pop(rel, None)
    baked.update(assets)
    meta.update(metadata)
    if not baked and not direct and not shadowed:
        return False
    node["_baked"] = baked
    meta.update(alternate_meta)
    by_path = {details["fullpath"]: key for key, details in meta.items()}
    for root_index, base in skipped.items():
        root_files = source_roots[root_index][3]
        for rel in root_files:
            root_files[rel] = by_path.get(os.path.abspath(os.path.join(base, rel)))
    for (base, *_), entries, (_, _, _, root_files) in zip(trees, linked_entries, source_roots):
        for rel in entries:
            if rel in root_files and root_files[rel] is None:
                root_files[rel] = linked_payloads.get(os.path.realpath(os.path.join(base, rel)))
    if action == "unarchive":
        # A placeholder can describe a raw lookup without being a possible
        # live payload. Keep it for lookup and account for reachability here.
        def needs_live_archive(index, directories, aliases, blocked, files):
            markers, hidden_directories, endpoints, _ = omitted_routes.get(index, ((), (), (), {}))
            if any(marker.endswith((":link", ":parent")) for marker in markers):
                # An unchecked route must still let the controller decide.
                return True
            def reachable(relative):
                return ((not trees[index][-2] or matches_basename_head(relative))
                        and not earlier_covers_role_route(relative, index, require_file=True))

            raw_paths = set(endpoints).union(rel for rel, key in files.items() if key is None and reachable(rel))
            layout = directories.difference(markers).union(hidden_directories)
            if raw_paths and (not literal_tail or any(_role_traversal_matches(
                    wanted_paths | raw_paths, raw_paths, layout, aliases, literal_tail))):
                return True
            # Native archive lookup selects the raw endpoint by existence,
            # then reads the normalized path in that same search root.
            raw_winners = {rel for rel, key in files.items() if key and reachable(rel)}
            raw_winners.update(rel for rel in blocked
                               if matches_parent_endpoint(os.path.basename(rel)) and reachable(rel))
            return _role_archive_needs_normalized_source(
                layout, aliases, blocked, files, raw_winners, source_head, basename_head, literal_tail)

        node["_baked_role_live_archive"] = "\0live" in direct.values() or any(
            needs_live_archive(index, directories, aliases, blocked, files)
            for index, (directories, aliases, blocked, files) in enumerate(source_roots)
        )
    node["_baked_meta"] = meta
    node["_baked_tree"] = subdir
    if direct:
        node["_baked_direct_sources"] = direct
    if shadowed:
        node["_baked_tree_shadowed"] = {rel: sorted(blockers.get(rel, set()) | roots) for rel, roots in shadowed.items()}
        baked["\0blocked"] = {"__ansiroll_source_error__": "an earlier role source is not a regular file"}
    node["_baked_tree_traversal"] = [
        (os.path.abspath(base), sorted(root_dirs),
         {**{path: target for path, target in sorted(root_aliases.items()) if target in root_dirs},
          **omitted_routes.get(index, ((), (), (), {}))[3]},
         dict(sorted(root_blocks.items())), root_files,
         _role_traversal_template_metadata(base, wanted, root_blocks, root_files, inode_groups)
         if subdir == "templates" and root_aliases else {}, conditional)
        for index, ((base, *_, conditional), (root_dirs, root_aliases, root_blocks, root_files)) in enumerate(
            zip(trees, source_roots))
    ]
    return True


def _raw_search_path(task, basedir):
    """The ansible_search_path magic var: base dirs without subdir expansion."""
    try:
        stack = list(task.get_search_path() or [])
    except Exception:
        stack = []
    return stack or [basedir]


def _search_dirs(task, basedir, subdir, tagged=False, explicit_subdir=False, track_conditional=False):
    """Directories DataLoader.path_dwim_relative_stack searches, in order, for
    a file under ``subdir`` (ansible/parsing/dataloader.py) as lookup plugins
    call it: each task search path (role-aware), then the loader basedir.
    With ``tagged``, each comes paired with whether it is a ``subdir`` dir.
    With ``track_conditional``, also mark expansions Core 2.21 omits when the
    rendered source already starts with ``subdir``."""
    loader = getattr(task, "_loader", None)
    try:
        stack = list(task.get_search_path() or [])
    except Exception:
        stack = []
    try:
        from ansible.utils.path import unfrackpath
    except ImportError:
        def unfrackpath(path, follow=False):
            return os.path.normpath(os.path.abspath(path))
    dirs = []
    for path in stack:
        upath = unfrackpath(path, follow=False)
        pb_base_dir = os.path.dirname(upath)
        # LookupBase.find_file_in_search_path passes is_role='role_path' in
        # the task vars, i.e. any role task; otherwise dwim detects roles.
        is_role = getattr(task, "_role", None) is not None
        if not is_role:
            try:
                is_role = bool(loader._is_role(path))
            except Exception:
                pass
        if is_role and pb_base_dir.endswith("/tasks"):
            dirs.append((os.path.join(os.path.dirname(pb_base_dir), subdir), True, False))
            dirs.append((pb_base_dir, False, False))
        if not explicit_subdir:
            dirs.append((os.path.join(upath, subdir), True, True))
        dirs.append((upath, False, False))
    try:
        base = loader.get_basedir()
    except Exception:
        base = basedir
    if not explicit_subdir:
        dirs.append((os.path.join(base, subdir), True, True))
    dirs.append((base, False, False))
    if not tagged:
        return [path for path, _, _ in dirs]
    if track_conditional:
        return dirs
    return [(path, tagged_subdir) for path, tagged_subdir, _ in dirs]


def _linked_role_source_patterns(src, *, keep_parent=False, allow_absolute=False, literal_loop=None, index_var=None):
    from jinja2 import Environment, TemplateSyntaxError, nodes

    try:
        parsed = Environment(keep_trailing_newline=True).parse(src)
    except TemplateSyntaxError:
        return None
    body = parsed.body
    assignments = (nodes.Assign, nodes.AssignBlock)
    output_nodes = [node for node in body if not isinstance(node, assignments)]
    if not output_nodes:
        return None

    def literal(node, index):
        if isinstance(node, nodes.Output) and node.nodes and isinstance(node.nodes[index], nodes.TemplateData):
            return node.nodes[index].data
        return ""

    head = literal(output_nodes[0], 0)
    complete_statement = (not (len(output_nodes) == 1 and isinstance(output_nodes[0], nodes.Output))
                          and not literal(output_nodes[-1], -1))
    if complete_statement and not allow_absolute:
        return None
    referenced = {name.name for name in parsed.find_all(nodes.Name) if name.ctx == "load"}
    index_names = {index_var, "ansible_index_var"} if index_var is not None else set()
    if literal_loop is not None and not isinstance(literal_loop[0], str):
        return None
    if literal_loop is None and index_names & referenced:
        return None
    bound_loop = literal_loop is not None and bool(
        ({literal_loop[0], "ansible_loop_var", "ansible_loop"} | index_names) & referenced)
    exact_only = complete_statement or bound_loop or (
        literal_loop is not None and _JINJA_RE.search(src) and _only_item(src))
    scalar_types = (str, int, float)

    def has_unknown(value):
        return isinstance(value, str) and "\0" in value

    def expand(sequence, bindings):
        paths = [("", bindings)]
        for node in sequence:
            variants = []
            for prefix, current in paths:
                choices = expand_node(node, current)
                if len(variants) + len(choices) > 128:
                    raise ValueError("too many linked source alternatives")
                for suffix, updated in choices:
                    if len(prefix) + len(suffix) > 4096:
                        raise OverflowError("expanded linked source pattern is too long")
                    variants.append((prefix + suffix, updated))
            paths = variants
        return paths

    def expand_assignment(node, bindings):
        target = node.target
        if not isinstance(target, nodes.Name):
            if allow_absolute:
                raise ValueError("unsupported archive source assignment")
            unknown = {name.name: "\0" for name in target.find_all(nodes.Name)}
            return [("", {**bindings, **unknown})]
        if target.name not in referenced:
            return [("", bindings)]
        if isinstance(node, nodes.Assign):
            if exact_only and isinstance(node.node, nodes.Name):
                values = [(bindings.get(node.node.name, "\0"), bindings)]
            elif exact_only and isinstance(node.node, nodes.Const) and isinstance(node.node.value, scalar_types):
                value = node.node.value
                if has_unknown(value):
                    raise ValueError("NUL in linked source literal")
                values = [(value, bindings)]
            else:
                values = expand_node(node.node, bindings)
        else:
            values = [("\0", bindings)]
            if node.filter is None:
                try:
                    values = expand(node.body, bindings)
                except ValueError:
                    if allow_absolute:
                        raise
                    # Captured output does not otherwise affect the path.
                    pass
            elif allow_absolute:
                raise ValueError("unsupported archive source capture filter")
        return [("", {**bindings, target.name: value}) for value, _ in values]

    def test_truth(test, bindings):
        if isinstance(test, nodes.Const):
            return bool(test.value)
        if not exact_only or not bindings:
            return None
        if isinstance(test, nodes.Name):
            if test.name not in bindings:
                return None
            value = bindings[test.name]
            if not has_unknown(value):
                return bool(value)
            raise ValueError("unsupported exact source condition")
        if isinstance(test, nodes.Not):
            truth = test_truth(test.node, bindings)
            return None if truth is None else not truth
        if isinstance(test, nodes.Compare) and len(test.ops) == 1:
            left, right = test.expr, test.ops[0].expr
            if isinstance(left, nodes.Const):
                left, right = right, left
            op = test.ops[0].op
            if (isinstance(left, nodes.Name) and left.name in bindings and not has_unknown(bindings[left.name])
                    and isinstance(right, nodes.Const) and op in ("eq", "ne")):
                equal = bindings[left.name] == right.value
                return equal if op == "eq" else not equal
        if any(node.name in bindings for node in test.find_all(nodes.Name)):
            raise ValueError("unsupported exact source condition")
        return None

    def expand_node(node, bindings):
        if node is None:
            # An inline conditional without an else emits an empty string
            # when combined with the rest of a path.
            return [("", bindings)]
        if isinstance(node, nodes.TemplateData):
            if allow_absolute and has_unknown(node.data):
                raise ValueError("NUL in linked source literal")
            return [(node.data, bindings)]
        if isinstance(node, nodes.Const) and isinstance(node.value, str):
            if allow_absolute and "\0" in node.value:
                raise ValueError("NUL in linked source literal")
            return [(node.value, bindings)]
        if isinstance(node, nodes.Name):
            return [(str(bindings.get(node.name, "\0")), bindings)]
        if isinstance(node, nodes.Add):
            if allow_absolute:
                raise ValueError("unsupported archive source expression")
            if exact_only:
                return [("\0", bindings)]
            # When an operand is a string, a successful addition preserves its
            # literal text even if the other operand is dynamic.
            return expand((node.left, node.right), bindings)
        if isinstance(node, (nodes.Output, nodes.Concat)):
            return expand(node.nodes, bindings)
        if isinstance(node, assignments):
            return expand_assignment(node, bindings)
        if isinstance(node, nodes.If):
            choices = []
            for branch in (node, *node.elif_):
                truth = test_truth(branch.test, bindings)
                if truth is not False:
                    choices.extend(expand(branch.body, bindings))
                if truth is True:
                    return choices
            return choices + expand(node.else_, bindings)
        if isinstance(node, nodes.CondExpr):
            truth = test_truth(node.test, bindings)
            branches = (node.expr1, node.expr2) if truth is None else (node.expr1 if truth else node.expr2,)
            return [path for branch in branches for path in expand_node(branch, bindings)]
        if isinstance(node, nodes.Expr):
            if allow_absolute:
                raise ValueError("unsupported archive source expression")
            return [("\0", bindings)]
        raise ValueError("unsupported linked source statement")

    bindings = ({},)
    if bound_loop:
        name, values = literal_loop
        bindings = []
        for index, value in enumerate(values):
            item = value if isinstance(value, scalar_types) and not has_unknown(value) else "\0"
            current = {name: item, "ansible_loop_var": name}
            if index_var is not None:
                current.update({index_var: index, "ansible_index_var": index_var})
            bindings.append(current)
    try:
        candidates = dict.fromkeys(path for binding in bindings for path, _ in expand(body, binding))
    except (ValueError, OverflowError):
        return None
    patterns = []
    for candidate in candidates:
        if (not candidate or (not allow_absolute and os.path.isabs(candidate))
                or (not keep_parent and ".." in candidate.split(os.sep))):
            continue
        # Complete statement paths and finite loop selections must resolve to
        # exact names. Unsupported output expressions cannot authorize a wildcard.
        if exact_only and "\0" in candidate:
            continue
        # These spellings require a directory, even after the variables render.
        if candidate.endswith((os.sep, os.sep + ".")):
            continue
        if allow_absolute and "\0" not in candidate:
            pattern = candidate
        elif allow_absolute:
            # Preserve every literal character so matching and Ansible lookup use the same spelling.
            if not candidate.strip("\0"):
                continue
            tokens = tuple(part for part in re.split("(\0)", candidate) if part)
            pattern = [(tokens, False)]
        else:
            pattern = _linked_role_source_pattern(candidate, keep_parent=keep_parent)
        patterns.append((candidate.partition("\0")[0], pattern))
    return (head, patterns) if patterns else None


def _linked_role_source_pattern(candidate, *, keep_parent=False):
    collapsed = re.sub("\0+", "\0", candidate)
    if keep_parent:
        segments = [part for part in collapsed.split(os.sep) if part not in ("", ".")]
    else:
        segments = os.path.normpath(collapsed).split(os.sep)
    pattern = []
    for index, segment in enumerate(segments):
        directory = index < len(segments) - 1
        # A substitution can supply a separator before or after a literal dot.
        segment = re.sub(r"\x00(?:\.\x00)+", "\0", segment)
        if segment.startswith(".\0"):
            segment = segment[1:]
        if directory and segment.endswith("\0."):
            segment = segment[:-1]
        optional = directory and "\0" in segment and segment.replace("\0", "") in ("", ".")
        if optional:
            # A wildcard may emit a directory followed by the dot component
            # that normalization removes, or leave the whole component empty.
            tokens = ("\0", "/")
        else:
            tokens = tuple(part for part in re.split("(\0)", segment) if part)
            if directory:
                tokens += ("/",)
        pattern.append((tokens, optional))
    return pattern


def _linked_role_source_matches(pattern, relative):
    # At most one position per character is retained after each token.
    positions = {0}
    for tokens, optional in pattern:
        # Empty and dot components can vanish on normalization.
        skipped = positions if optional else ()
        for token in tokens:
            if token == "\0":
                positions = set(range(min(positions), len(relative) + 1))
            else:
                positions = {index + len(token) for index in positions if relative.startswith(token, index)}
            if not positions:
                break
        positions.update(skipped)
        if not positions:
            return False
    return len(relative) in positions


def _linked_role_source_prefix(pattern):
    """Return the literal prefix and whether the pattern can extend it."""
    prefix = ""
    for tokens, optional in pattern:
        if optional:
            return prefix, True
        literal, dynamic, _ = "".join(tokens).partition("\0")
        prefix += literal
        if dynamic:
            return prefix, True
    return prefix, False


def _open_linked_role_source(resolved_path, *, anchor=os.sep, anchor_info=None):
    """Open a validated real path without following replacement symlinks."""
    prefix = anchor.rstrip(os.sep) + os.sep
    if not resolved_path.startswith(prefix):
        raise OSError("source is not below its lookup directory")
    *directories, filename = resolved_path[len(prefix):].split(os.sep)
    if ".." in directories or filename in ("", ".", ".."):
        raise OSError("source is not below its lookup directory")
    directory_flags = (_ROLE_DIRECTORY_SEARCH_FLAG or os.O_RDONLY) | os.O_DIRECTORY | os.O_NOFOLLOW
    parent = os.open(anchor, directory_flags)
    try:
        if anchor_info is not None:
            current_anchor = os.stat(anchor, follow_symlinks=False)
            if (not os.path.samestat(anchor_info, os.fstat(parent))
                    or not os.path.samestat(anchor_info, current_anchor)
                    or os.path.realpath(anchor) != anchor):
                raise OSError("source directory changed during lookup")
        for directory in directories:
            child = os.open(directory, directory_flags, dir_fd=parent)
            os.close(parent)
            parent = child
        return os.open(filename, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=parent)
    finally:
        os.close(parent)


def _open_portable_absolute_tree_source(resolved, *, authored, selected, root, anchor, anchor_info):
    try:
        return _open_linked_role_source(resolved, anchor=anchor, anchor_info=anchor_info)
    except PermissionError:
        # Without O_PATH or O_SEARCH, a directory can allow path traversal
        # even when it cannot be opened for reading. Use the already selected
        # canonical file path and compare identities before exposing the fd.
        pass

    def validate_paths():
        if (os.path.realpath(anchor) != anchor
                or not os.path.samestat(anchor_info, os.stat(anchor, follow_symlinks=False))):
            raise OSError("source directory changed during lookup")
        if (not _visible_below(resolved, root)
                or os.path.realpath(resolved) != resolved or os.path.realpath(authored) != resolved
                or not os.path.samestat(selected, os.stat(resolved, follow_symlinks=False))
                or not os.path.samestat(selected, os.stat(authored))):
            raise OSError("source changed during lookup")

    if not stat.S_ISREG(selected.st_mode):
        raise _NonregularRoleSource(authored, selected.st_mode)
    validate_paths()
    fd = os.open(resolved, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise _NonregularRoleSource(resolved, info.st_mode)
        if not os.path.samestat(selected, info):
            raise OSError("source changed during lookup")
        validate_paths()
    except BaseException:
        os.close(fd)
        raise
    return fd


def _role_source_roots(task, basedir):
    magic = _role_magic(task) or {}
    return tuple(root for root in
                 (basedir, magic.get("role_path"), *(magic.get("ansible_parent_role_paths") or ())) if root)


def _role_source_path_allowed(absolute, target, roots):
    """Respect linked source filters while allowing declared roots reached through symlinks."""
    return target == absolute or any(
        os.path.commonpath((absolute, root)) == root
        and os.path.join(real_root, os.path.relpath(absolute, root)) == target
        for root, real_root in roots.items()
    ) or (any(_visible_below(absolute, root) for root in roots)
          and any(_visible_below(target, root) for root in roots.values()))


def _role_source_identity(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _bake_linked_role_sources(task, basedir, subdir, src, ordinary, contents, inode_groups):
    """Bake direct lookup candidates separately from the legacy parent-path map."""
    from collections import deque
    from pathlib import Path

    # A direct override requires Ansible to resolve the task's search path.
    if getattr(task, "_loader", None) is None:
        return {}, {}, {}, {}
    parsed = _linked_role_source_patterns(src)
    if parsed is None:
        return {}, {}, {}, {}
    head, patterns = parsed
    possible_prefixes = {_linked_role_source_prefix(pattern) for _, pattern in patterns}
    prefix = os.path.normpath(head.rpartition(os.sep)[0])
    if prefix == ".":
        prefix = ""
    source_roots = _role_source_roots(task, basedir)
    real_roots = tuple(os.path.realpath(root) for root in source_roots)
    roots = dict(zip(map(os.path.abspath, source_roots), real_roots))

    def visible(path):
        return any(_visible_below(path, root) for root in real_roots)

    winners = {}

    def source_for(relative):
        if relative not in winners:
            winners[relative] = _find_role_source_path(task, subdir, relative)
        winner = winners[relative]
        return os.path.abspath(winner) if winner else None

    def lookup_paths(relative):
        matching_heads = [prefix for prefix, pattern in patterns if _linked_role_source_matches(pattern, relative)]
        if not matching_heads:
            return
        if relative.startswith("~") or relative.split(os.sep, 1)[0] == subdir:
            # A leading "." changes action-subdir and home-path handling.
            if any(not prefix.startswith(".") for prefix in matching_heads):
                yield relative
            if any(not prefix or prefix.startswith(".") for prefix in matching_heads):
                yield "./" + relative
        else:
            yield relative

    def source_spellings(relative, is_subdir):
        yield relative
        if is_subdir:
            yield os.path.join(subdir, relative)

    direct, pending = {}, {}
    ordinary_by_path = {os.path.normpath(meta["fullpath"]): relative for relative, meta in ordinary.items()}
    for relative, meta in ordinary.items():
        for lookup_path in lookup_paths(relative):
            winner = source_for(lookup_path)
            if os.path.normpath(meta["fullpath"]) != winner:
                direct[lookup_path] = ordinary_by_path.get(winner)
                if winner is not None and direct[lookup_path] is None:
                    pending.setdefault(winner, []).append(lookup_path)

    # An ordinary spelling may resolve to a known winner under a different
    # spelling. Keep its ancestors even when that path misses the pattern.
    pending_parents = {str(parent) for winner in pending for parent in Path(winner).parents}

    def may_have_sources(path, base, is_subdir):
        if ("", True) in possible_prefixes or os.path.normpath(path) in pending_parents:
            return True
        relative = os.path.relpath(path, base)
        if relative == ".":
            return True
        for spelling in source_spellings(relative, is_subdir):
            directory = spelling + os.sep
            if any(prefix.startswith(directory) or (can_extend and directory.startswith(prefix))
                   for prefix, can_extend in possible_prefixes):
                return True
        return False

    assets, metadata, payloads = {}, {}, {}
    newline = ""
    remaining_linked_visits = 4096
    # Finish paths with the current number of symlinks before expanding paths
    # with one more, even when a path has many ordinary directories.
    pending_dirs, next_hop_dirs = deque(), deque()
    for base, is_subdir in dict.fromkeys(_search_dirs(task, basedir, subdir, tagged=True)):
        if not prefix and not is_subdir:
            continue
        tree = os.path.join(base, prefix)
        if not may_have_sources(tree, base, is_subdir):
            continue
        real_tree = os.path.realpath(tree)
        if not any(_visible_below(tree, root) for root in source_roots) or not visible(real_tree):
            continue
        # The fixed prefix can require linked lookup before the walk expands
        # any additional symlinks.
        pending_dirs.append((tree, base, is_subdir, real_tree != os.path.abspath(tree)))
    expanding_aliases = False
    while pending_dirs or next_hop_dirs:
        if not pending_dirs:
            pending_dirs, next_hop_dirs = next_hop_dirs, pending_dirs
            expanding_aliases = True
        if expanding_aliases:
            if not remaining_linked_visits:
                break
            remaining_linked_visits -= 1
        root, base, is_subdir, linked = pending_dirs.popleft()
        step = next(os.walk(root), None)
        if step is None:
            continue
        _, dirs, files = step
        for name in sorted(dirs):
            path = os.path.join(root, name)
            if name.startswith(".") or not may_have_sources(path, base, is_subdir):
                continue
            target = os.path.realpath(path)
            if not visible(target):
                continue
            child_is_link = os.path.islink(path)
            queue = next_hop_dirs if child_is_link else pending_dirs
            if (expanding_aliases or child_is_link) and len(queue) >= remaining_linked_visits:
                continue
            queue.append((path, base, is_subdir, linked or child_is_link))
        for name in sorted(files):
            if name.startswith("."):
                continue
            path = os.path.normpath(os.path.join(root, name))
            relative = os.path.relpath(path, base)
            # A linked root may need an action-prefixed spelling for an asset
            # already baked by the ordinary walk.
            if not linked and path in ordinary_by_path:
                continue
            paths_to_bake = list(pending.get(path, ()))
            if linked:
                for spelling in source_spellings(relative, is_subdir):
                    for lookup_path in lookup_paths(spelling):
                        winner = source_for(lookup_path)
                        if winner is None:
                            continue
                        winner_key = ordinary_by_path.get(winner)
                        direct.setdefault(lookup_path, winner_key)
                        if path == winner and winner_key is None:
                            paths_to_bake.append(lookup_path)
            if not paths_to_bake:
                continue
            resolved_path = os.path.realpath(path)
            if not visible(resolved_path) or not os.path.isfile(resolved_path):
                continue
            key = "\0" + paths_to_bake[0]  # Cannot collide with a filesystem pathname.
            try:
                fd = _open_linked_role_source(resolved_path)
                try:
                    info = os.fstat(fd)
                    if not stat.S_ISREG(info.st_mode):
                        continue
                    identity = _role_source_identity(info)
                    if identity not in contents:
                        with os.fdopen(fd, "r", encoding="utf-8", errors="surrogateescape", newline=newline,
                                       closefd=False) as file:
                            contents[identity] = file.read()
                    assets[key] = contents[identity]
                finally:
                    os.close(fd)
            except OSError:
                continue
            metadata[key] = _baked_role_source_metadata(path, info, inode_groups)
            payloads.setdefault(resolved_path, key)
            direct.update(dict.fromkeys(paths_to_bake, key))
    for spelling, key in direct.items():
        winner = winners[spelling]
        if key is None and winner and _role_source_path_allowed(winner, os.path.realpath(winner), roots):
            direct[spelling] = "\0live"
    if subdir == "templates":
        for spelling, key in direct.items():
            if key not in (None, "\0live") and winners[spelling].endswith(os.sep + spelling):
                meta = metadata[key] if key in metadata else ordinary[key]
                meta.setdefault("lookup_roots", {})[spelling] = winners[spelling][:-len(spelling)]
    return assets, metadata, direct, payloads


def _only_item(src):
    """True if every Jinja expression in src is exactly `item`."""
    for m in _JINJA_RE.finditer(src):
        if m.group(0)[2:-2].strip() != "item":
            return False
    return True


def _role_magic(task):
    """Role-context magic vars (role_name, role_path, ...) for a role task."""
    role = getattr(task, "_role", None)
    if role is None:
        return None
    out = {}
    try:
        out["role_name"] = role._role_name
        out["ansible_role_name"] = role.get_name()
        out["role_path"] = role._role_path
        out["role_uuid"] = str(role._uuid)
        out["ansible_collection_name"] = getattr(role, "_role_collection", None) or None
        parents = []
        parent_paths = []
        seen = set()
        stack = list(getattr(role, "_parents", None) or [])
        while stack:
            p = stack.pop(0)
            if id(p) in seen:
                continue
            seen.add(id(p))
            parents.append(p._role_name)
            parent_paths.append(p._role_path)
            stack.extend(getattr(p, "_parents", None) or [])
        if parents:  # unset entirely for roles that were not included/imported
            out["ansible_parent_role_names"] = parents
            out["ansible_parent_role_paths"] = parent_paths
    except Exception:
        pass
    return out or None


def _role_vars(task):
    """Return (role_defaults, role_vars) for a role task, or ({}, {})."""
    role = getattr(task, "_role", None)
    if role is None:
        return {}, {}
    defaults, rvars = {}, {}
    try:
        defaults = dict(role.get_default_vars(dep_chain=task.get_dep_chain()) or {})
    except Exception:
        pass
    try:
        # Dependency roles inherit the including role's parameters, while
        # their own vars still take precedence over the parent's role vars.
        for parent in (getattr(role, "_parents", None) or []):
            rvars.update(parent.get_vars(include_params=False) or {})
        rvars.update(role.get_vars(include_params=False) or {})
    except Exception:
        pass
    return defaults, rvars


def _role_params(task):
    """Role params ({role: x, var: value}) for a role task.

    VariableManager.get_vars merges them after the set_fact/register cache
    (ansible/vars/manager.py: "role params"), unlike role vars.
    """
    role = getattr(task, "_role", None)
    if role is None:
        return {}
    try:
        return dict(role.get_role_params(task.get_dep_chain()) or {})
    except Exception:
        return {}


def _clean_args(args):
    if not isinstance(args, dict):
        return {}
    return dict(args)


def _tag_loop_values(task, loop):
    if getattr(task, "loop_with", None) == "fileglob" and isinstance(loop, list):
        # The compiler uses raw paths for baking, but lookup results must
        # reach the runtime as data, just like results of runtime lookups.
        return [{"__ansiroll_unsafe__": path} for path in loop]
    if isinstance(loop, dict) and "__ansiroll_lookup" in loop:
        return dict(loop, terms=_tag_untrusted(loop["terms"]))
    return _tag_untrusted(loop)


def _loop_of(task, basedir):
    loop = getattr(task, "loop", None)
    # with_fileglob is a controller-side lookup: expand the globs now (the
    # controller has the files) so the matched paths can be baked.
    if getattr(task, "loop_with", None) == "fileglob" and isinstance(loop, list):
        return _expand_fileglob(task, loop, basedir)
    loop_with = getattr(task, "loop_with", None)
    if loop_with in ("sequence", "list", "items", "flattened", "together",
                     "dict", "nested", "cartesian", "indexed_items"):
        if loop_with == "cartesian":
            loop_with = "nested"
        return {"__ansiroll_lookup": loop_with, "terms": loop}
    return loop


def _expand_fileglob(task, patterns, basedir):
    # Mirrors Ansible's fileglob lookup: returns matching FILES only (no dirs).
    import glob as _glob
    dirs = _search_dirs(task, basedir, "files")
    matched = []
    for pat in patterns:
        if not isinstance(pat, str):
            continue
        if os.path.isabs(pat):
            matched.extend(sorted(_glob.glob(pat)))
            continue
        for base in dirs:
            found = sorted(_glob.glob(os.path.join(base, pat)))
            if found:
                matched.extend(os.path.abspath(p) for p in found)
                break
    seen, out = set(), []
    for m in matched:
        if m not in seen and os.path.isfile(m):
            seen.add(m)
            out.append(m)
    return out


def _loop_control(task):
    lc = getattr(task, "loop_control", None)
    if lc is None:
        return {}
    out = {}
    if getattr(lc, "extended", None) is not None:
        out["loop_extended"] = _boolean_or_template(lc.extended)
    if getattr(lc, "extended_allitems", None) is not None:
        out["loop_extended_allitems"] = _boolean_or_template(lc.extended_allitems)
    bw = getattr(lc, "break_when", None)
    if bw:
        out["loop_break_when"] = _conditions(bw)
    pause = getattr(lc, "pause", None)
    if pause:
        out["loop_pause"] = _numeric_or_template(pause, float)
    return out


def _index_var(task, *, preserve_empty=False):
    lc = getattr(task, "loop_control", None)
    name = getattr(lc, "index_var", None)
    return name if preserve_empty else name or None


def _loop_var(task):
    lc = getattr(task, "loop_control", None)
    if lc is not None and getattr(lc, "loop_var", None):
        return lc.loop_var
    return "item"


def _loop_label(task):
    lc = getattr(task, "loop_control", None)
    if lc is not None and getattr(lc, "label", None):
        return lc.label
    return None


def _numeric_or_template(value, cast):
    if value is None:
        return 0
    try:
        return cast(value)
    except (TypeError, ValueError):
        return value  # templated value; the runtime resolves it per-host


def _ignore_errors_keywords(task):
    value = _boolean_or_template(task.ignore_errors)
    result = {"ignore_errors": value}
    if isinstance(value, str):
        try:
            from ansible.playbook.base import Sentinel

            inherited = task._get_parent_attribute("ignore_errors", omit=True)
        except (ImportError, TypeError):  # Older cores use the keyword default.
            return result
        if inherited is not Sentinel and inherited is not None:
            result["ignore_errors_on_omit"] = _boolean_or_template(inherited)
    return result


def _execution_keyword(task, keyword, *, node_key=None):
    from ansible.playbook.base import Sentinel

    key = node_key or keyword
    value = getattr(task, keyword, None)
    if (keyword == "diff" and value is None and _core_version() >= (2, 17)
            and task._get_parent_attribute(keyword) is None):
        # Copy uses the task's diff flag directly starting in 2.17.
        # An unset flag can also resolve to None when compiling outside the CLI.
        value = False
    if isinstance(value, _AppliedExecutionFlag):
        binding = _execution_omit_fallback(value, keyword=keyword, task=task)
        result = {key: binding}
        if keyword == "become":
            result[key + "_on_omit"] = binding
        return result
    if keyword == "check_mode" and value is None and _core_version() >= (2, 14):
        # The public value is None for both an unset keyword and an explicit
        # null. Core 2.14+ dispatches modules using the task's flag directly.
        if task._get_parent_attribute(keyword) is None:
            return {key: None, "check_mode_null": True}
    value = _tag_untrusted(value)
    result = {key: value}
    if keyword in ("check_mode", "diff") and isinstance(value, str):
        try:
            inherited = task._get_parent_attribute(keyword, omit=True)
        except TypeError:
            inherited = Sentinel
        if inherited is Sentinel:
            if keyword == "check_mode":
                result[key + "_on_omit"] = "invocation"
        elif isinstance(inherited, _AppliedExecutionFlag):
            result[key + "_on_omit"] = _execution_omit_fallback(inherited)
        elif _core_version() < (2, 19):
            result[key + "_on_omit"] = bool(inherited)
        else:
            from ansible.module_utils.parsing.convert_bool import boolean

            # Core validates the restored task keyword without rendering it.
            try:
                result[key + "_on_omit"] = boolean(inherited) if inherited is not None else False
            except TypeError:
                result[key + "_on_omit"] = "invalid"
    elif keyword == "become" and _is_execution_flag_template(value, keyword):
        # Before Core 2.14, omitting a keyword restored the field default.
        version = _core_version()
        inherited = task._get_parent_attribute(keyword, omit=True) if version >= (2, 14) else Sentinel
        if version < (2, 19) and inherited is not Sentinel:
            result[key + "_on_omit"] = bool(inherited)
        else:
            result[key + "_on_omit"] = _execution_omit_fallback(inherited, keyword=keyword, task=task)
    elif _is_templated(value) and _core_version() >= (2, 19):
        inherited = task._get_parent_attribute(keyword, omit=True)
        if inherited is not Sentinel:
            result[key + "_on_omit"] = _execution_omit_fallback(inherited, keyword=keyword, task=task)
    return result


def _execution_omit_fallback(value, *, keyword=None, task=None):
    from ansible.module_utils.parsing.convert_bool import boolean
    from ansible.playbook.base import Sentinel

    if isinstance(value, _AppliedExecutionFlag):
        binding = {"__ansiroll_apply_flag__": value.keyword}
        if keyword == "become" and task is not None:
            # Suppress only this apply field. Core can then discover a role
            # dependency's own keyword or another enclosing apply field.
            parent = task._parent
            while parent is not None and getattr(parent, "_become", Sentinel) is not value:
                parent = getattr(parent, "_parent", None)
            if parent is not None:
                parent.become = Sentinel
                try:
                    inherited = task._get_parent_attribute("become", omit=True)
                    fallback = _execution_omit_fallback(inherited, keyword=keyword, task=task)
                    if fallback != value.caller_fallback:
                        binding["on_omit"] = fallback
                finally:
                    parent.become = value
        return binding
    if value is Sentinel:
        if keyword == "check_mode":
            return {"__ansiroll_invocation_check_mode__": True}
        if keyword == "become":
            from ansible import constants as C, context

            return bool(context.CLIARGS.get("become", C.DEFAULT_BECOME))
        return None
    if _is_execution_flag_template(value, keyword):
        return _tag_untrusted(value)
    try:
        return boolean(value) if value is not None else False
    except TypeError:
        return "invalid"


def _boolean_or_template(value):
    """Defer validation and preserve the trust of keyword expressions."""
    return False if value is None else _tag_untrusted(value)


def _register_of(task):
    """Normalize 2.21's implicit register projection to the legacy var name."""
    value = getattr(task, "register", None)
    if not isinstance(value, dict):
        return str(value) if value else None
    if len(value) == 1:
        name, expression = next(iter(value.items()))
        if str(expression) == "_task.polymorphic_result":
            return str(name)
    raise ValueError(
        "ansiroll: explicit register projections are not supported yet: %r"
        % value
    )


def _as_list(value):
    if value is None:
        return []
    if isinstance(value, (list, tuple)):
        return list(value)
    return [value]
