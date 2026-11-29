"""Regressions for compiler/loader/CLI behavior, checked against ansible-playbook."""

import base64
import errno
import io
import json
import os
import re
import stat
import subprocess
import sys
import zipfile
from contextlib import contextmanager
from datetime import datetime
from types import SimpleNamespace

import pytest

pytest.importorskip("ansible")

from ansiroll.cli import _load_extra_vars, main  # noqa: E402
from ansiroll.compiler import compile_playbook  # noqa: E402
from ansible.release import __version__ as ANSIBLE_VERSION  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
RECAP_RE = re.compile(
    r"ok=(\d+)\s+changed=(\d+)\s+unreachable=(\d+)\s+failed=(\d+)\s+"
    r"skipped=(\d+)\s+rescued=(\d+)\s+ignored=(\d+)"
)
MSG_RE = re.compile(r'^\s*"msg": "(.*)",?$', re.M)


def _env():
    env = dict(os.environ)
    env["PYTHONPATH"] = ROOT + os.pathsep + env.get("PYTHONPATH", "")
    env["ANSIBLE_COLLECTIONS_PATH"] = os.path.join(ROOT, "collections")
    env["ANSIBLE_DEPRECATION_WARNINGS"] = "False"
    env["ANSIBLE_NOCOLOR"] = "1"
    env["ANSIBLE_STDOUT_CALLBACK"] = "default"
    return env


@pytest.mark.parametrize("source", [
    "{{ name }}",
    "{{ role_name }}",
    "{{ query('ansible.builtin.varnames', '^profile') }}",
    "{{ lookup('ansible.builtin.template', 'display.j2') }}",
    "{{ 'display' | context_selector }}",
])
def test_controller_include_defers_unproven_vars_file_dependencies(monkeypatch, source):
    from types import SimpleNamespace

    from ansiroll import loader

    play = SimpleNamespace(vars_files=["settings-{{ profile }}.yml"])
    task = SimpleNamespace(_play=play)
    includes = loader._IncludeVariables({}, {}, set(), controller_execution=True)
    includes.incomplete = True
    monkeypatch.setattr(loader, "_include_template_variables", lambda *_: ({}, ({},)))
    assert loader._template_include_value(task, source, includes) is loader._UNRESOLVED_INCLUDE_VALUE


def _write(base, files):
    for rel, text in files.items():
        path = base / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)


def _summary(text):
    match = RECAP_RE.search(text)
    assert match, text
    return MSG_RE.findall(text), tuple(int(x) for x in match.groups())


def _ansible(playbook, *args, strategy="linear", returncode=None):
    env = dict(_env(), ANSIBLE_STRATEGY=strategy)
    proc = subprocess.run(
        [os.path.join(os.path.dirname(sys.executable), "ansible-playbook"),
         "-i", "localhost,", "-c", "local",
         "-e", "ansible_python_interpreter=" + sys.executable, str(playbook)] + list(args),
        cwd=str(playbook.parent), env=env, capture_output=True, text=True,
    )
    if returncode is not None:
        assert proc.returncode == returncode, proc.stdout + proc.stderr
    return _summary(proc.stdout)


def _ansiroll(playbook, tmp_path, *compile_args, cwd=None, returncode=None):
    out = tmp_path / "compiled.py"
    proc = subprocess.run(
        [sys.executable, "-m", "ansiroll.cli", "compile", str(playbook),
         "-o", str(out)] + list(compile_args),
        cwd=cwd or ROOT, env=_env(), capture_output=True, text=True,
    )
    assert proc.returncode == 0, proc.stderr
    run = subprocess.run([sys.executable, str(out)], cwd=str(playbook.parent),
                         env=_env(), capture_output=True, text=True)
    if returncode is not None:
        assert run.returncode == returncode, run.stdout + run.stderr
    return _summary(run.stdout + run.stderr)


def _task_nodes(nodes):
    for node in nodes:
        if node.get("type") == "block":
            for key in ("block", "rescue", "always"):
                for child in _task_nodes(node.get(key) or []):
                    yield child
        else:
            yield node
            for child in _task_nodes(node.get("tasks") or []):
                yield child


def _bundle_json(source, entry="plays.json"):
    data = re.search(r"_ANSIROLL_DATA_BUNDLE = b'([^']*)'", source).group(1)
    archive = zipfile.ZipFile(io.BytesIO(base64.b64decode(data)))
    return json.loads(archive.read(entry).decode("utf-8"))


@pytest.mark.parametrize("action, subdir", [("template", "templates"), ("copy", "files")])
@pytest.mark.parametrize("literal_loop", [False, True, "whole"])
@pytest.mark.parametrize("basename", ["app.txt", ".app.txt"])
def test_literal_role_source_reads_loader_normalized_path(tmp_path, monkeypatch, action, subdir, literal_loop,
                                                         basename):
    monkeypatch.setenv("ANSIROLL_TEST_ROLE_SOURCE_NAME", "selected")
    source = "${ANSIROLL_TEST_ROLE_SOURCE_NAME}/" + basename
    role_sources = "roles/r/" + subdir + "/"
    lookup_path = tmp_path / (role_sources + source)
    selected_path = tmp_path / (role_sources + "selected/" + basename)
    dest = tmp_path / "installed"
    rendered_name = "{{ item }}/" + basename if literal_loop else source
    loop = "  loop: ['${ANSIROLL_TEST_ROLE_SOURCE_NAME}']\n" if literal_loop else ""
    if literal_loop == "whole":
        rendered_name = "{{ item }}"
        loop = "  loop: ['%s']\n" % source
    selected = "selected payload\n"
    if action == "template":
        selected = "{{ template_fullpath }} ({{ template_mtime.year }})\n"
    _write(tmp_path, {
        "pb.yml": "- hosts: localhost\n  gather_facts: false\n  roles: [r]\n",
        "roles/r/tasks/main.yml": (
            f"- {action}:\n    src: '{rendered_name}'\n    dest: '{dest}'\n    mode: preserve\n" + loop
        ),
        role_sources + source: "lookup payload\n",
        role_sources + "selected/" + basename: selected,
    })
    lookup_path.chmod(0o640)
    selected_path.chmod(0o644)
    lookup_timestamp = datetime(2020, 6, 1).timestamp()
    selected_timestamp = datetime(2021, 6, 1).timestamp()
    os.utime(lookup_path, (lookup_timestamp, lookup_timestamp))
    os.utime(selected_path, (selected_timestamp, selected_timestamp))

    playbook = tmp_path / "pb.yml"
    native = _ansible(playbook, returncode=0)
    expected = (f"{lookup_path} (2020)\n", 0o640) if action == "template" else (selected, 0o644)
    assert (dest.read_text(), dest.stat().st_mode & 0o777) == expected
    dest.unlink()

    assert _ansiroll(playbook, tmp_path, returncode=0) == native
    assert (dest.read_text(), dest.stat().st_mode & 0o777) == expected


@pytest.mark.parametrize("authored, normalized, resolved", [
    ("link/../app.txt", "selected/.app.txt", None),
    ("link/../.app.txt", "selected/.app.txt", "selected/.other.txt"),
    ("link/../.app.txt", ".selected/.app.txt", None),
    ("link/../.app.txt", "selected/.app.txt", "../outside/.app.txt"),
])
def test_literal_role_source_keeps_hidden_normalized_paths_excluded(tmp_path, monkeypatch, authored, normalized,
                                                                    resolved):
    from ansiroll import loader

    root = tmp_path / "role"
    _write(root, {"lookup.txt": "lookup fixture", resolved or normalized: "excluded fixture"})
    if resolved:
        spelling = root / normalized
        spelling.parent.mkdir(parents=True, exist_ok=True)
        spelling.symlink_to(root / resolved)
    task = SimpleNamespace(
        _role=SimpleNamespace(_role_path=str(root)),
        _loader=SimpleNamespace(path_dwim=lambda _: str(root / normalized)),
    )
    monkeypatch.setattr(loader, "_find_needle", lambda *_: str(root / "lookup.txt"))
    monkeypatch.setattr(loader, "_checked_role_source", lambda *_, **__: pytest.fail("excluded source was opened"))

    node = {"action": "template", "args": {"src": authored}}
    loader._bake_sources(node, task, str(root))
    assert "outside the visible" in node["_baked"][authored]["__ansiroll_source_error__"]


def test_literal_role_source_retries_normalized_read(tmp_path, monkeypatch):
    import errno

    from ansiroll import loader

    monkeypatch.setenv("ANSIROLL_TEST_ROLE_SOURCE_NAME", "selected")
    _write(tmp_path, {
        "pb.yml": "- hosts: localhost\n  gather_facts: false\n  roles: [r]\n",
        "roles/r/tasks/main.yml": "- copy: {src: '${ANSIROLL_TEST_ROLE_SOURCE_NAME}/app.txt', dest: installed}\n",
        "roles/r/files/${ANSIROLL_TEST_ROLE_SOURCE_NAME}/app.txt": "lookup payload\n",
        "roles/r/files/selected/app.txt": "selected payload\n",
    })
    selected_path = str(tmp_path / "roles/r/files/selected/app.txt")
    attempts = []
    open_linked = loader._open_linked_role_source

    def try_open(path):
        if path == selected_path:
            attempts.append(path)
            if len(attempts) == 1:
                raise BlockingIOError(errno.EAGAIN, "temporarily unavailable")
        return open_linked(path)

    monkeypatch.setattr(loader, "_open_linked_role_source", try_open)
    artifact, _ = compile_playbook(str(tmp_path / "pb.yml"))
    task = next(node for node in _task_nodes(_bundle_json(artifact)[0]["tasks"]) if node.get("special") == "copy")
    assert "__ansiroll_asset__" in task["_baked"]["${ANSIROLL_TEST_ROLE_SOURCE_NAME}/app.txt"]
    assert attempts == [selected_path, selected_path]


def test_literal_role_source_requires_normalized_lookup_to_resolve(tmp_path, monkeypatch):
    from ansiroll import loader

    source = str(tmp_path / "fixture.txt")
    normalized = str(tmp_path / "missing.txt")
    task = SimpleNamespace(
        _role=SimpleNamespace(_role_path=str(tmp_path)),
        _loader=SimpleNamespace(path_dwim=lambda _: normalized),
    )
    monkeypatch.setattr(loader, "_find_needle", lambda *_: source)
    monkeypatch.setattr(loader, "_checked_role_source", lambda *_, **__: pytest.fail("unresolved path was opened"))

    node = {"action": "template", "args": {"src": "fixture.txt"}}
    loader._bake_sources(node, task, str(tmp_path))
    assert "No such file" in node["_baked"]["fixture.txt"]["__ansiroll_source_error__"]


@pytest.mark.parametrize("search_descriptors", [True, False])
def test_literal_role_source_preserves_descriptor_metadata_for_same_file(tmp_path, monkeypatch, search_descriptors):
    from ansiroll import loader

    source = tmp_path / "fixture.txt"
    source.write_text("first payload")
    source.chmod(0o640)
    replacement = tmp_path / "replacement.txt"
    replacement.write_text("second payload")
    replacement.chmod(0o644)
    lookup_path = str(tmp_path) + "/./fixture.txt"
    task = SimpleNamespace(
        _role=SimpleNamespace(_role_path=str(tmp_path)),
        _loader=SimpleNamespace(path_dwim=lambda _: str(source)),
    )
    monkeypatch.setattr(loader, "_find_needle", lambda *_: lookup_path)
    checked_open = loader._checked_role_source

    @contextmanager
    def replace_after_open(path, *, opener=None):
        if not search_descriptors:
            assert opener is None
        with checked_open(path, opener=opener) as opened:
            replacement.replace(source)
            yield opened

    if not search_descriptors:
        monkeypatch.setattr(loader, "_ROLE_DIRECTORY_SEARCH_FLAG", None, raising=False)
    monkeypatch.setattr(loader, "_checked_role_source", replace_after_open)
    node = {"action": "template", "args": {"src": "fixture.txt"}}
    loader._bake_sources(node, task, str(tmp_path))
    assert node["_baked"]["fixture.txt"] == "first payload"
    assert node["_baked_meta"]["fixture.txt"]["mode"] == 0o640


def test_user_dicts_shaped_like_plugins_are_not_externalized(tmp_path):
    _write(tmp_path, {"pb.yml": """
- hosts: localhost
  gather_facts: false
  vars:
    repos:
      - {name: app, kind: git, source: "https://example.invalid/app.git"}
    inline: {kind: k, name: n, source: inline}
  tasks:
    - debug: msg="{{ repos[0].source }}"
    - debug:
        msg: "{{ inline.source }}"
""", "filter_plugins/f.py": """
class FilterModule(object):
    def filters(self):
        return {"shout": lambda v: str(v).upper()}
""", "pb2.yml": """
- hosts: localhost
  gather_facts: false
  tasks:
    - debug: msg="{{ 'x' | shout }}"
"""})
    expected = _ansible(tmp_path / "pb.yml")
    assert expected[0] == ["https://example.invalid/app.git", "inline"]
    assert _ansiroll(tmp_path / "pb.yml", tmp_path) == expected
    assert _ansiroll(tmp_path / "pb2.yml", tmp_path) == _ansible(tmp_path / "pb2.yml")


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="requires FIFOs")
def test_compile_dynamic_role_sources_skips_unused_fifos(tmp_path):
    _write(tmp_path, {"pb.yml": """
- hosts: localhost
  gather_facts: false
  roles: [r]
""", "roles/r/tasks/main.yml": """
- set_fact: {selection: app}
- template: {src: "sites/{{ selection }}.j2", dest: /unused}
""", "roles/r/templates/sites/app.j2": "regular template\n"})
    sites = tmp_path / "roles/r/templates/sites"
    os.mkfifo(sites / "unused.txt")
    (sites / "linked.j2").symlink_to("unused.txt")

    artifact = tmp_path / "compiled.py"
    subprocess.run([sys.executable, "-m", "ansiroll.cli", "compile", str(tmp_path / "pb.yml"), "-o", str(artifact)],
                   cwd=ROOT, env=_env(), capture_output=True, check=True, timeout=15)
    template = next(node for node in _task_nodes(_bundle_json(artifact.read_text())[0]["tasks"])
                    if node.get("action", "").endswith("template"))
    assert set(template["_baked"]) == {"sites/app.j2"}


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="requires FIFOs")
@pytest.mark.parametrize("replacement", ["fifo", "denied-fifo", "directory", "socket"])
def test_compile_dynamic_role_source_checks_opened_file(tmp_path, monkeypatch, replacement):
    import errno
    import socket
    from types import SimpleNamespace

    from ansiroll import loader
    from ansiroll.runtime import Runtime

    _write(tmp_path, {"earlier/sites/app.j2": "regular template\n",
                      "earlier/sites/swap.j2": "previous regular file\n",
                      "later/sites/swap.j2": "later template\n"})
    (tmp_path / "later/sites/branch").mkdir()
    target = tmp_path / "earlier/sites/swap.j2"
    open_fd = os.open
    opened = []
    if replacement == "socket":
        socket_path = target.with_name("s")
        with monkeypatch.context() as patch, socket.socket(socket.AF_UNIX) as listener:
            patch.chdir(socket_path.parent)
            listener.bind(socket_path.name)

    def swap_then_open(path, flags):
        if path == str(target):
            assert flags & os.O_NONBLOCK
            target.unlink()
            if replacement == "fifo":
                os.mkfifo(target)
            elif replacement == "denied-fifo":
                os.mkfifo(target, mode=0)
                raise PermissionError(errno.EACCES, os.strerror(errno.EACCES), path)
            elif replacement == "socket":
                os.rename(socket_path, path)
            else:
                target.mkdir()
            fd = open_fd(path, flags)
            opened.append(fd)
            return fd
        return open_fd(path, flags)

    roots = [(str(tmp_path / name), True) for name in ("earlier", "later")]
    monkeypatch.setattr(loader, "_search_dirs", lambda *args, **kwargs: roots)
    monkeypatch.setattr(os, "open", swap_then_open)
    node = {}
    task = SimpleNamespace(_role=object())
    assert loader._bake_search_tree(node, task, str(tmp_path), "templates", "sites/{{ selection }}.j2")
    assert node["_baked"]["sites/app.j2"] == "regular template\n"
    direct = Runtime._baked_source_key(node, "sites/swap.j2")
    with pytest.raises(RuntimeError, match="not a regular file"):
        Runtime({}, "", {})._asset_text(node["_baked"][direct])
    traversed = Runtime._baked_source_key(node, "sites/branch/../swap.j2")
    assert node["_baked"][traversed] == "later template\n"
    if replacement in ("socket", "denied-fifo"):
        assert not opened
    else:
        assert len(opened) == 1
        with pytest.raises(OSError):
            os.fstat(opened[0])


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="requires FIFOs")
def test_compile_dynamic_role_source_does_not_substitute_later_file(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from ansiroll import loader
    from ansiroll.runtime import Runtime

    _write(tmp_path, {"earlier/sites/keep.j2": "keep\n", "later/sites/app.j2": "wrong template\n"})
    os.mkfifo(tmp_path / "earlier/sites/app.j2")
    roots = [(str(tmp_path / name), True) for name in ("earlier", "later")]
    monkeypatch.setattr(loader, "_search_dirs", lambda *args, **kwargs: roots)
    node = {}
    assert loader._bake_search_tree(node, SimpleNamespace(_role=object()), str(tmp_path), "templates",
                                    "sites/{{ selection }}.j2")
    assert node["_baked"]["sites/keep.j2"] == "keep\n"
    key = Runtime._baked_source_key(node, "sites/app.j2")
    with pytest.raises(RuntimeError, match="not a regular file"):
        Runtime({}, "", {})._asset_text(node["_baked"][key])


def test_compile_dynamic_role_source_retries_transient_lease(tmp_path, monkeypatch):
    import errno

    from ansiroll import loader

    source = tmp_path / "app.j2"
    source.write_text("regular template\n")
    open_fd = os.open
    attempts = []

    def busy_once(path, flags):
        attempts.append(path)
        if len(attempts) <= 2:
            raise BlockingIOError(errno.EWOULDBLOCK, "write lease is active", path)
        return open_fd(path, flags)

    monkeypatch.setattr(os, "open", busy_once)
    monkeypatch.setattr(loader.time, "sleep", lambda _seconds: None)
    os.close(loader._open_role_source(str(source)))
    assert attempts == [str(source)] * 3

    def still_busy(path, flags):
        raise BlockingIOError(errno.EWOULDBLOCK, "write lease is active", path)

    monkeypatch.setattr(os, "open", still_busy)
    with pytest.raises(ValueError, match="cannot bake role source .*app.j2"):
        loader._open_role_source(str(source))


@pytest.mark.parametrize(("template", "selected", "unrelated"), [
    ("sites/{{ selection }}.j2", "sites/app.j2", "sites/.env"),
    ("sites/prod-{{ selection }}.j2", "sites/prod-web.j2", "sites/staging-private.j2"),
    ("sites/prod-   {{- selection }}.j2", "sites/prod-web.j2", "sites/staging-private.j2"),
    ("sites/{{ selection }}.j2", "sites/app.j2", "sites/notes.txt"),
    ("sites/{{ selection -}}   .j2", "sites/app.j2", "sites/notes.txt"),
    ("sites/{{ selection | default('}}') }}.j2", "sites/app.j2", "sites/notes.txt"),
    ("sites/{{ selection }}.j2 ", "sites/app.j2 ", "sites/app.j2"),
    ("sites/{{ selection }}.j2\n", "sites/app.j2\n", "sites/app.j2"),
    ("sites/{{ selection }}/templates/app.j2", "sites/prod/templates/app.j2", "sites/notes/app.j2"),
    ("sites/{{ selection }}/keep/../templates/app.j2", "sites/prod/templates/app.j2", "sites/notes.txt"),
    ("sites/{{ selection }}/keep/../templates/app.j2", "sites/prod/templates/app.j2", "sites/notes/app.j2"),
])
def test_compile_dynamic_role_source_ignores_unrelated_locked_files(tmp_path, monkeypatch, template, selected, unrelated):
    from types import SimpleNamespace

    from ansiroll import loader

    _write(tmp_path, {selected: "usable template\n", unrelated: "unrelated\n"})
    original_open = loader._open_role_source

    def open_source(path):
        assert path == str(tmp_path / selected), "an unrelated path reached the role source reader"
        return original_open(path)

    monkeypatch.setattr(loader, "_search_dirs", lambda *args, **kwargs: [(str(tmp_path), True)])
    monkeypatch.setattr(loader, "_open_role_source", open_source)
    node = {}
    assert loader._bake_search_tree(node, SimpleNamespace(_role=object()), str(tmp_path), "templates",
                                    template)
    assert node["_baked"] == {selected: "usable template\n"}


def test_compile_dynamic_role_source_preserves_bare_expression_resolution(tmp_path):
    _write(tmp_path, {"pb.yml": """
- hosts: localhost
  gather_facts: false
  roles: [r]
""", "roles/r/tasks/main.yml": """
- set_fact: {selection: app}
- template: {src: "{{ selection }} ", dest: "rendered.txt"}
""", "roles/r/templates/app": "selected template\n"})

    _ansiroll(tmp_path / "pb.yml", tmp_path, returncode=0)
    assert (tmp_path / "rendered.txt").read_text() == "selected template\n"


def test_compile_dynamic_role_source_keeps_a_reachable_parent_path(tmp_path):
    _write(tmp_path, {"pb.yml": """
- hosts: localhost
  gather_facts: false
  vars: {selection: 'dir/../fallback'}
  roles: [r]
""", "roles/r/tasks/main.yml": """
- template: {src: "sites/prod-{{ selection }}.j2", dest: "rendered.txt"}
""", "roles/r/templates/sites/prod-dir/placeholder": "not a template",
        "roles/r/templates/sites/fallback.j2": "selected through parent traversal\n"})
    _ansiroll(tmp_path / "pb.yml", tmp_path, returncode=0)
    assert (tmp_path / "rendered.txt").read_text() == "selected through parent traversal\n"


def test_compile_dynamic_role_source_prefix_keeps_symlink_parent_path(tmp_path):
    _write(tmp_path, {"pb.yml": """
- hosts: localhost
  gather_facts: false
  vars: {selection: app}
  roles: [r]
""", "roles/r/tasks/main.yml": """
- template: {src: "link/../prod-{{ selection }}.j2", dest: "rendered.txt"}
""", "roles/r/templates/prod-app.j2": "normalized template\n",
        "roles/r/templates/nested/prod-app.j2": "traversed template\n"})
    templates = tmp_path / "roles/r/templates"
    (templates / "nested/child").mkdir()
    (templates / "link").symlink_to("nested/child", target_is_directory=True)
    playbook = tmp_path / "pb.yml"
    expected = _ansible(playbook, returncode=0)
    output = tmp_path / "rendered.txt"
    assert output.read_text() == "normalized template\n"
    output.unlink()
    assert _ansiroll(playbook, tmp_path, returncode=0) == expected
    assert output.read_text() == "normalized template\n"


@pytest.mark.parametrize(("target", "selection"), [
    ("roles/r/templates/shared", "alias/sub"), ("shared", "alias/sub"), ("shared", "alias/back/sub"),
])
def test_compiled_template_preserves_raw_traversal_metadata(tmp_path, target, selection):
    later = "templates/sites/" + selection.rsplit("/", 1)[0]
    _write(tmp_path, {"pb.yml": """
- hosts: localhost
  gather_facts: false
  roles: [r]
""", "roles/r/tasks/main.yml": """
- set_fact: {selection: %s}
- template: {src: "sites/{{ selection }}/../app.j2", dest: "rendered.txt", mode: preserve}
""" % selection, target + "/app.j2": "{{ template_fullpath }}\n", later + "/app.j2": "later\n"})
    templates = tmp_path / "roles/r/templates"
    (templates / "sites").mkdir(parents=True)
    shared = tmp_path / target
    (shared / "sub").mkdir()
    alias_target = shared
    if "/back/" in selection:
        alias_target = shared / "child"
        alias_target.mkdir()
        (alias_target / "back").symlink_to("..", target_is_directory=True)
    (templates / "sites/alias").symlink_to(alias_target, target_is_directory=True)
    (shared / "app.j2").chmod(0o640)
    (tmp_path / later / "sub").mkdir()
    output = tmp_path / "rendered.txt"
    playbook = tmp_path / "pb.yml"

    _ansible(playbook, returncode=0)
    expected_path = output.read_text()
    output.unlink()
    _ansiroll(playbook, tmp_path, returncode=0)
    assert output.read_text() == expected_path == str(templates / "sites" / selection / "../app.j2") + "\n"
    assert output.stat().st_mode & 0o777 == 0o640


def test_compiled_template_honors_rendered_action_prefix_before_parent_traversal(tmp_path):
    _write(tmp_path, {"pb.yml": """
- hosts: localhost
  gather_facts: false
  roles: [r]
""", "roles/r/tasks/main.yml": """
- set_fact: {selection: templates/branch/../app}
- template: {src: "{{ selection }}.j2", dest: "rendered.txt"}
""", "roles/r/templates/app.j2": "single prefix\n",
        "roles/r/templates/templates/app.j2": "double prefix\n"})
    templates = tmp_path / "roles/r/templates"
    (templates / "branch").mkdir()
    (templates / "templates/branch").mkdir()
    output = tmp_path / "rendered.txt"
    playbook = tmp_path / "pb.yml"

    _ansible(playbook, returncode=0)
    expected = output.read_text()
    output.unlink()
    _ansiroll(playbook, tmp_path, returncode=0)
    assert output.read_text() == expected == ("single prefix\n" if _CORE >= (2, 21) else "double prefix\n")


def test_compiled_template_can_traverse_above_a_literal_scan_prefix(tmp_path):
    _write(tmp_path, {"pb.yml": """
- hosts: localhost
  gather_facts: false
  roles: [r]
""", "roles/r/tasks/main.yml": """
- set_fact: {selection: sub}
- template: {src: "sites/alias/{{ selection }}/../../app.j2", dest: "rendered.txt"}
""", "roles/r/templates/sites/app.j2": "normalized template\n",
        "roles/r/templates/shared/app.j2": "raw lookup target\n"})
    templates = tmp_path / "roles/r/templates"
    (templates / "shared/child/sub").mkdir(parents=True)
    (templates / "sites/alias").symlink_to("../shared/child", target_is_directory=True)
    playbook = tmp_path / "pb.yml"
    output = tmp_path / "rendered.txt"

    _ansible(playbook, returncode=0)
    expected = output.read_text()
    output.unlink()
    _ansiroll(playbook, tmp_path, returncode=0)
    assert output.read_text() == expected == "normalized template\n"


def test_compiled_template_counts_only_real_components_in_literal_prefix(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from ansiroll import loader
    from ansiroll.runtime import Runtime

    root = tmp_path / "templates"
    (root / "sites/area").mkdir(parents=True)
    _write(root, {"app.j2": "normalized template\n"})
    monkeypatch.setattr(loader, "_search_dirs", lambda *args, **kwargs: [(str(root), True)])
    node = {"action": "template"}
    assert loader._bake_search_tree(node, SimpleNamespace(_role=object()), str(tmp_path), "templates",
                                    "sites/./area/{{ selection }}/../../app.j2")
    key = Runtime._baked_source_key(node, "sites/./area//../../app.j2")
    assert node["_baked"][key] == "normalized template\n"


@pytest.mark.parametrize("shared", ["shared/", ""], ids=["nested-ancestor", "search-base"])
@pytest.mark.parametrize("src", ["sites/{{ group }}/sibling/app.j2", "sites/{{ group }}.j2"])
def test_role_traversal_keeps_earlier_sibling_route(tmp_path, monkeypatch, shared, src):
    from types import SimpleNamespace

    from ansiroll import loader
    from ansiroll.runtime import Runtime

    earlier, later = tmp_path / "earlier", tmp_path / "later"
    _write(earlier, {"sites/sibling/app.j2": "normalized", shared + "sibling/app.j2": "lookup only"})
    _write(later, {"sites/sibling/app.j2": "later"})
    (earlier / (shared + "child")).mkdir()
    (earlier / "sites/alias").symlink_to("../" + shared + "child", target_is_directory=True)
    (later / "sites/alias").mkdir()
    roots = [(str(root), True) for root in (earlier, later)]
    monkeypatch.setattr(loader, "_search_dirs", lambda *args, **kwargs: roots)

    task = {"action": "template"}
    assert loader._bake_search_tree(task, SimpleNamespace(_role=object()), str(tmp_path), "templates", src)
    raw = "sites/alias/../sibling/app.j2"
    key, meta = Runtime._baked_role_traversal(task, raw)
    assert task["_baked"][key] == "normalized"
    assert meta["fullpath"] == os.path.join(earlier, raw)
    assert "lookup only" not in task["_baked"].values()


@pytest.mark.parametrize("layout", ["different-target", "finite-cycle", "base-leaf"])
@pytest.mark.parametrize("same_inode", [False, True], ids=["distinct", "hardlink"])
def test_role_traversal_keeps_raw_metadata_for_linked_only_payload(tmp_path, monkeypatch, layout, same_inode):
    from types import SimpleNamespace

    from ansiroll import loader
    from ansiroll.runtime import Runtime

    root = tmp_path / "templates"
    source, task_loader = "sites/{{ group }}/../app.j2", None
    if layout == "different-target":
        raw, target = "shared/other/app.j2", root / "shared/other/pivot"
        target.mkdir(parents=True)
    elif layout == "finite-cycle":
        raw, target = "shared/app.j2", root / "shared/base"
    else:
        raw, target = "app.j2", root / "child"
        target.mkdir(parents=True)
        source, task_loader = "sites/{{ group }}.j2", object()
        monkeypatch.setattr(loader, "_find_role_source_path",
                            lambda task, subdir, path: str(root / path) if (root / path).exists() else None)
    _write(root, {"shared/base/app.j2": "normalized", raw: "lookup only"})
    (root / "shared/base/link").symlink_to(target, target_is_directory=True)
    (root / "sites").mkdir()
    (root / "sites/alias").symlink_to("../shared/base", target_is_directory=True)
    payload = root / "shared/base/app.j2"
    payload.chmod(0o640)
    if same_inode:
        (root / raw).unlink()
        os.link(payload, root / raw)
        descriptor = payload.stat()
        original_fstat = os.fstat

        def payload_stat(fd):
            info = original_fstat(fd)
            if not os.path.samestat(info, descriptor):
                return info
            fields = list(info)
            fields[stat.ST_MODE] = stat.S_IFREG | 0o640
            return os.stat_result(fields)

        monkeypatch.setattr(os, "fstat", payload_stat)
    (root / raw).chmod(0o750)
    monkeypatch.setattr(loader, "_search_dirs", lambda *args, **kwargs: [(str(root), True)])

    task = {"action": "template"}
    assert loader._bake_search_tree(task, SimpleNamespace(_role=object(), _loader=task_loader),
                                    str(tmp_path), "templates", source)
    key, meta = Runtime._baked_role_traversal(task, "sites/alias/link/../app.j2")
    assert task["_baked"][key] == "normalized"
    assert meta["mode"] == (0o640 if same_inode else 0o750)


def test_role_traversal_reads_linked_payloads_only_for_matching_lexical_routes(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from ansiroll import loader

    root = tmp_path / "templates"
    _write(root, {"sites/app.j2": "normalized", "shared/app.j2": "unrelated"})
    (root / "sites/prod-group").mkdir()
    (root / "shared/child").mkdir()
    (root / "sites/alias").symlink_to("../shared", target_is_directory=True)
    monkeypatch.setattr(loader, "_search_dirs", lambda *args, **kwargs: [(str(root), True)])

    task = {"action": "template"}
    assert loader._bake_search_tree(task, SimpleNamespace(_role=object()), str(tmp_path), "templates",
                                    "sites/prod-{{ group }}/../app.j2")
    assert task["_baked"] == {"sites/app.j2": "normalized"}


def test_literal_parent_in_source_head_keeps_eligible_linked_payload(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from ansiroll import loader
    from ansiroll.runtime import Runtime

    root = tmp_path / "templates"
    _write(tmp_path, {"shared/app.j2": "from shared"})
    (root / "outer").mkdir(parents=True)
    (root / "alias").symlink_to("../shared", target_is_directory=True)
    monkeypatch.setattr(loader, "_search_dirs", lambda *args, **kwargs: [(str(root), True)])
    task = {"action": "template"}
    assert loader._bake_search_tree(task, SimpleNamespace(_role=object()), str(tmp_path), "templates",
                                    "outer/../alias/{{ name }}.j2")
    key = Runtime._baked_source_key(task, "outer/../alias/app.j2")
    assert task["_baked"][key] == "from shared"


def test_role_parent_payload_requires_literal_prefix(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from ansiroll import loader

    earlier, later = tmp_path / "earlier", tmp_path / "later"
    _write(earlier, {"app.j2": "no prefix"})
    _write(later, {"sites/app.j2": "reachable"})
    roots = [(str(root), True) for root in (earlier, later)]
    monkeypatch.setattr(loader, "_search_dirs", lambda *args, **kwargs: roots)
    task = {}
    assert loader._bake_search_tree(task, SimpleNamespace(_role=object()), str(tmp_path), "templates",
                                    "sites/{{ name }}/../app.j2")
    assert task["_baked"] == {"sites/app.j2": "reachable"}


def test_role_skipped_root_reuses_discovery_for_different_endpoints(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from ansiroll import loader

    bare, templates = tmp_path / "bare", tmp_path / "templates"
    _write(bare, {"unrelated/nested/app.j2": "unrelated", ".cache/app.j2": "hidden"})
    (bare / "unrelated/nested/deep").mkdir()
    (bare / "unrelated/other").mkdir()
    (bare / "unrelated/other/alias").symlink_to("../nested/deep", target_is_directory=True)
    _write(templates, {"app.j2": "app", "other.txt": "other"})
    monkeypatch.setattr(loader, "_search_dirs", lambda *args, **kwargs: [(str(bare), False), (str(templates), True)])
    walks = []
    original_walk = os.walk

    def track_walk(path, *args, **kwargs):
        walks.append(path)
        return original_walk(path, *args, **kwargs)

    monkeypatch.setattr(os, "walk", track_walk)
    cache = {}
    for extension in ("j2", "txt"):
        task = {}
        assert loader._bake_search_tree(task, SimpleNamespace(_role=object()), str(tmp_path), "templates",
                                        "{{ name }}." + extension, source_walk_cache=cache)
        _, directories, aliases, blocked, files, _, _ = task["_baked_tree_traversal"][0]
        assert any(path.startswith("\0hidden:") for path in directories)
        assert ".cache" not in directories
        if extension == "j2":
            assert "unrelated/nested" in directories
            assert aliases == {"unrelated/other/alias": "unrelated/nested/deep"}
        else:
            assert all(path.startswith("\0hidden:") for path in directories)
            assert aliases == {}
        assert (blocked, files) == ({}, {})
        assert "hidden" not in task["_baked"].values()
        assert "unrelated" not in task["_baked"].values()
    assert walks.count(str(bare)) == 1


def test_role_skipped_root_retains_visible_routes_that_can_select_a_file(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from ansiroll import loader
    from ansiroll.runtime import Runtime

    bare, templates = tmp_path / "bare", tmp_path / "templates"
    _write(bare, {"app.j2": "skipped", "routes/nested/note.txt": "unrelated", ".cache/note.txt": "hidden"})
    _write(templates, {"app.j2": "later"})
    (templates / "routes/nested").mkdir(parents=True)
    monkeypatch.setattr(loader, "_search_dirs", lambda *args, **kwargs: [(str(bare), False), (str(templates), True)])
    task = {"action": "template"}
    assert loader._bake_search_tree(task, SimpleNamespace(_role=object()), str(tmp_path), "templates", "{{ name }}.j2")
    assert Runtime._baked_source_key(task, "routes/nested/../../app.j2") == "\0live"
    _, directories, _, _, files, _, _ = task["_baked_tree_traversal"][0]
    assert "routes/nested" in directories and ".cache" not in directories
    assert files == {"app.j2": None}
    assert "skipped" not in task["_baked"].values()


@pytest.mark.parametrize(("skipped_dir", "has_early_source", "route"), [
    (".scratch", True, "single"), (".unrelated", True, "single"), (".scratch", False, "single"),
    (".scratch", True, "missing-child"), (".scratch", True, "existing-child"),
    (".scratch", False, "existing-child"),
])
def test_role_skipped_root_revalidates_a_hidden_cancellation_without_saving_names(
        tmp_path, monkeypatch, skipped_dir, has_early_source, route):
    from types import SimpleNamespace

    from ansiroll import loader
    from ansiroll.runtime import Runtime

    bare, templates = tmp_path / "bare", tmp_path / "templates"
    if has_early_source:
        _write(bare, {"app.j2": "skipped"})
    _write(templates, {"app.j2": "later"})
    (bare / skipped_dir).mkdir(parents=True)
    (templates / ".scratch").mkdir()
    if route != "single":
        (templates / ".scratch/nested").mkdir()
    if route == "existing-child":
        (bare / skipped_dir / "nested").mkdir()
    monkeypatch.setattr(loader, "_search_dirs", lambda *args, **kwargs: [(str(bare), False), (str(templates), True)])
    task = {"action": "template"}
    assert loader._bake_search_tree(task, SimpleNamespace(_role=object()), str(tmp_path), "templates", "{{ name }}.j2")
    source = ".scratch/../app.j2" if route == "single" else ".scratch/nested/../../app.j2"
    key = Runtime._baked_source_key(task, source)
    if has_early_source and skipped_dir == ".scratch" and route != "missing-child":
        assert key == "\0live"
    else:
        assert task["_baked"][key] == "later"
    assert all(skipped_dir not in path for path in task["_baked_tree_traversal"][0][1])


@pytest.mark.parametrize("has_endpoint", [False, True])
def test_role_skipped_root_checks_omitted_dot_endpoint(tmp_path, monkeypatch, has_endpoint):
    from types import SimpleNamespace

    from ansiroll import loader
    from ansiroll.runtime import Runtime

    early, late = tmp_path / "early", tmp_path / "late"
    (early / ".scratch").mkdir(parents=True)
    _write(late, {".scratch/.app.j2": "later fixture"})
    if has_endpoint:
        _write(early, {".scratch/.app.j2": "live fixture"})
    roots = [(str(early), False), (str(late), True)]
    monkeypatch.setattr(loader, "_search_dirs", lambda *args, **kwargs: roots)
    task = {"action": "template"}
    assert loader._bake_search_tree(task, SimpleNamespace(_role=object()), str(tmp_path), "templates", "{{ name }}.j2")

    key = Runtime._baked_source_key(task, ".scratch/../.scratch/.app.j2")
    if has_endpoint:
        assert key == "\0live"
    else:
        assert task["_baked"][key] == "later fixture"


@pytest.mark.parametrize("has_matching_directory", [False, True])
def test_skipped_role_root_keeps_routes_only_when_a_fixed_head_can_enter_them(
        tmp_path, monkeypatch, has_matching_directory):
    from types import SimpleNamespace

    from ansiroll import loader
    from ansiroll.runtime import Runtime

    bare, templates = tmp_path / "bare", tmp_path / "templates"
    _write(bare, {"prod-app.j2": "first", "unrelated/nested/note.txt": "unrelated"})
    _write(templates, {"prod-app.j2": "later"})
    if has_matching_directory:
        (bare / "prod-entry").mkdir()
    monkeypatch.setattr(loader, "_search_dirs", lambda *args, **kwargs: [(str(bare), False), (str(templates), True)])
    task = {"action": "template"}
    assert loader._bake_search_tree(task, SimpleNamespace(_role=object()), str(tmp_path), "templates",
                                    "prod-{{ name }}.j2")
    _, directories, _, _, files, _, _ = task["_baked_tree_traversal"][0]
    assert files == {"prod-app.j2": None}
    assert ("unrelated/nested" in directories) is has_matching_directory
    if has_matching_directory:
        raw = "prod-entry/../unrelated/nested/../../prod-app.j2"
        assert Runtime._baked_source_key(task, raw) == "\0live"


@pytest.mark.parametrize("case", ["skipped_directory", "skipped_shared_directory", "bare_regular",
                                  "walked_regular", "raw_mode"])
def test_compiled_template_separates_raw_and_normalized_search_candidates(tmp_path, case):
    _write(tmp_path, {"pb.yml": """
- hosts: localhost
  gather_facts: false
  roles: [r]
""", "roles/r/tasks/main.yml": """
- set_fact: {selection: branch/../app}
- template: {src: "{{ selection }}.j2", dest: "rendered.txt", mode: preserve}
""", "templates/app.j2": "later template\n"})
    later = tmp_path / "templates"
    (later / "branch").mkdir()
    bare = case in ("skipped_directory", "skipped_shared_directory", "bare_regular")
    early = tmp_path / ("roles/r" if bare else "roles/r/templates")
    if case in ("bare_regular", "walked_regular", "raw_mode"):
        _write(early, {"app.j2": "earlier template\n"})
        (early / "app.j2").chmod(0o640)
    if case in ("skipped_directory", "skipped_shared_directory", "raw_mode"):
        target = (tmp_path if case == "skipped_shared_directory" else early) / "other"
        (target / "pivot").mkdir(parents=True)
        (target / "app.j2").mkdir(mode=0o750)
        (early / "branch").symlink_to(target / "pivot", target_is_directory=True)
    playbook = tmp_path / "pb.yml"
    output = tmp_path / "rendered.txt"
    if case in ("skipped_directory", "skipped_shared_directory"):
        _ansible(playbook, returncode=2)
        _ansiroll(playbook, tmp_path, returncode=1)
        assert not output.exists()
        return

    _ansible(playbook, returncode=0)
    content, mode = output.read_text(), output.stat().st_mode & 0o777
    output.unlink()
    _ansiroll(playbook, tmp_path, returncode=0)
    assert output.read_text() == content
    assert output.stat().st_mode & 0o777 == mode
    assert content == ("earlier template\n" if case == "raw_mode" else "later template\n")
    if case == "raw_mode":
        assert mode == 0o750
    if case == "bare_regular":
        # A plain lookup selects the bare role root. Its bytes aren't in
        # the artifact but the strategy can fetch the regular controller file.
        output.unlink()
        tasks = tmp_path / "roles/r/tasks/main.yml"
        tasks.write_text(tasks.read_text().replace("branch/../app", "app"))
        _ansible(playbook, strategy="ansiroll.core.ansiroll", returncode=0)
        assert output.read_text() == "earlier template\n"


@pytest.mark.parametrize("dynamic_tree", [False, True], ids=["explicit", "absolute-tree"])
def test_baked_source_checks_descriptor_type_before_reading(tmp_path, monkeypatch, dynamic_tree):
    from types import SimpleNamespace

    from ansiroll import loader

    source = tmp_path / "templates/app.j2"
    _write(tmp_path, {"templates/app.j2": "regular input\n"})
    source_info = source.stat()
    original_open = os.open
    original_fstat = os.fstat
    original_fdopen = os.fdopen
    source_opens = []

    def checked_open(path, flags, *args, **kwargs):
        fd = original_open(path, flags, *args, **kwargs)
        if os.path.samestat(original_fstat(fd), source_info):
            source_opens.append(flags)
        return fd

    def nonregular_descriptor(fd):
        info = original_fstat(fd)
        if os.path.samestat(info, source_info):
            return SimpleNamespace(st_mode=stat.S_IFIFO)
        return info

    def checked_reader(fd, *args, **kwargs):
        assert not os.path.samestat(original_fstat(fd), source_info), "nonregular descriptor reached fdopen"
        return original_fdopen(fd, *args, **kwargs)

    monkeypatch.setattr(os, "open", checked_open)
    monkeypatch.setattr(os, "fstat", nonregular_descriptor)
    monkeypatch.setattr(os, "fdopen", checked_reader)
    node = {"action": "template"}
    if dynamic_tree:
        assert loader._bake_absolute_tree(node, str(source.parent / "{{ selection }}.j2"), str(tmp_path), True)
    else:
        node["args"] = {"src": str(source)}
        task = SimpleNamespace(_loader=SimpleNamespace(path_dwim_relative_stack=lambda *args: str(source)),
                               get_search_path=lambda: [str(tmp_path)])
        loader._bake_sources(node, task, str(tmp_path))
    assert len(source_opens) == 1 and source_opens[0] & os.O_NONBLOCK
    assert "not a regular file" in node["_baked"][str(source)]["__ansiroll_source_error__"]
    assert "_baked_meta" not in node


@pytest.mark.parametrize("changed", [None, "directory", "source"])
@pytest.mark.parametrize("spelling", ["canonical", "dot", "linked-file", "linked-tree", "linked-sibling"])
def test_baked_absolute_tree_can_anchor_below_search_only_ancestor(tmp_path, monkeypatch, changed, spelling):
    import errno

    from ansiroll import loader

    anchor = tmp_path / "search-only" / "templates"
    anchor.mkdir(parents=True)
    source = anchor / "app.j2"
    opened_anchor = anchor
    if spelling == "linked-file":
        target = anchor / "payload.txt"
        target.write_text("ordinary fixture")
        source.symlink_to(target.name)
    elif spelling == "linked-sibling":
        opened_anchor = anchor.with_name("shared")
        opened_anchor.mkdir()
        (opened_anchor / "payload.txt").write_text("ordinary fixture")
        source.symlink_to("../shared/payload.txt")
    else:
        source.write_text("ordinary fixture")
    if spelling == "linked-tree":
        logical_tree = anchor.with_name("alias")
        logical_tree.symlink_to(anchor.name, target_is_directory=True)
    else:
        logical_tree = anchor
    checks = {"directory": opened_anchor.stat(), "source": source.stat()}
    original_open, original_fstat = os.open, os.fstat

    def open_search_only(path, flags, *args, **kwargs):
        if path == "search-only" and flags & os.O_DIRECTORY:
            raise PermissionError(errno.EACCES, "directory is only searchable", path)
        return original_open(path, flags, *args, **kwargs)

    def fstat_descriptor(fd):
        info = original_fstat(fd)
        if changed is not None and os.path.samestat(info, checks[changed]):
            return SimpleNamespace(st_dev=info.st_dev, st_ino=info.st_ino + 1, st_mode=info.st_mode)
        return info

    monkeypatch.setattr(loader, "_ROLE_DIRECTORY_SEARCH_FLAG", None)
    monkeypatch.setattr(os, "open", open_search_only)
    monkeypatch.setattr(os, "fstat", fstat_descriptor)
    node = {"action": "template"}
    prefix = str(logical_tree) + ("/./" if spelling == "dot" else "/")
    assert loader._bake_absolute_tree(node, prefix + "{{ selection }}.j2", str(tmp_path), True)
    baked = node["_baked"][prefix + source.name]
    if changed is None:
        assert baked == "ordinary fixture"
    else:
        assert changed + " changed during lookup" in baked["__ansiroll_source_error__"]


@pytest.mark.parametrize("case", [None, "directory", "descriptor", "authored", "canonical", "nonregular",
                                 "outside", "excluded"])
def test_baked_absolute_tree_can_open_a_file_under_a_search_only_parent(tmp_path, monkeypatch, case):
    import errno

    from ansiroll import loader

    base = tmp_path / "playbook"
    relative = {"outside": "outside/payload.txt", "excluded": "playbook/.excluded/payload.txt"}.get(
        case, "playbook/shared/payload.txt")
    _write(tmp_path, {relative: "ordinary fixture"})
    destination = tmp_path / relative
    tree = base / "templates"
    tree.mkdir(parents=True)
    source = tree / "app.j2"
    source.symlink_to(destination)
    canonical = str(destination)
    anchor = str(destination.parent)
    source_info = destination.stat()
    directory_attempted = False
    source_opens = []
    actual_open, actual_fstat, actual_stat = os.open, os.fstat, os.stat
    actual_realpath, actual_fdopen = os.path.realpath, os.fdopen

    def open_path(path, flags, *args, **kwargs):
        nonlocal directory_attempted
        if path == anchor and flags & os.O_DIRECTORY:
            directory_attempted = True
            raise PermissionError(errno.EACCES, "directory is only searchable", path)
        if path == canonical:
            source_opens.append(flags)
        return actual_open(path, flags, *args, **kwargs)

    def directory_stat(path, *args, **kwargs):
        info = actual_stat(path, *args, **kwargs)
        if case == "directory" and directory_attempted and path == anchor:
            return SimpleNamespace(st_dev=info.st_dev, st_ino=info.st_ino + 1, st_mode=info.st_mode)
        return info

    def file_stat(fd):
        info = actual_fstat(fd)
        if os.path.samestat(info, source_info):
            if case == "descriptor":
                return SimpleNamespace(st_dev=info.st_dev, st_ino=info.st_ino + 1, st_mode=info.st_mode)
            if case == "nonregular":
                return SimpleNamespace(st_dev=info.st_dev, st_ino=info.st_ino, st_mode=stat.S_IFIFO)
        return info

    def realpath(path, *args, **kwargs):
        if source_opens and ((case == "authored" and path == str(source))
                             or (case == "canonical" and path == canonical)):
            return str(base / "replacement")
        return actual_realpath(path, *args, **kwargs)

    def fdopen(fd, *args, **kwargs):
        if os.path.samestat(actual_fstat(fd), source_info):
            assert case is None, "a mismatched or excluded source reached the content reader"
        return actual_fdopen(fd, *args, **kwargs)

    monkeypatch.setattr(loader, "_ROLE_DIRECTORY_SEARCH_FLAG", None)
    monkeypatch.setattr(os, "open", open_path)
    monkeypatch.setattr(os, "fstat", file_stat)
    monkeypatch.setattr(os, "stat", directory_stat)
    monkeypatch.setattr(os.path, "realpath", realpath)
    monkeypatch.setattr(os, "fdopen", fdopen)
    node = {"action": "template"}
    baked = loader._bake_absolute_tree(node, str(tree / "{{ selection }}.j2"), str(base), True)
    if case in ("outside", "excluded"):
        assert not baked and not source_opens and not directory_attempted
        return
    assert baked and directory_attempted
    payload = node["_baked"][str(source)]
    if case is None:
        assert payload == "ordinary fixture"
        assert len(source_opens) == 1
        assert source_opens[0] & os.O_NONBLOCK
        assert source_opens[0] & os.O_NOFOLLOW
    else:
        assert "_baked_meta" not in node
        assert "changed during lookup" in payload["__ansiroll_source_error__"] or (
            case == "nonregular" and "not a regular file" in payload["__ansiroll_source_error__"]
        )


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="requires a POSIX FIFO")
def test_compile_dynamic_role_source_prefix_keeps_blocker_from_earlier_root(tmp_path):
    _write(tmp_path, {"pb.yml": """
- hosts: localhost
  gather_facts: false
  vars: {selection: 'branch/../fallback'}
  roles: [r]
""", "roles/r/tasks/main.yml": """
- template: {src: "sites/prod-{{ selection }}.j2", dest: "rendered.txt"}
""", "roles/r/sites/prod-other/placeholder": "",
        "roles/r/sites/fallback.j2": "unreachable earlier template\n",
        "templates/sites/prod-branch/placeholder": "",
        "templates/sites/fallback.j2": "selected template\n"})
    early = tmp_path / "roles/r/templates/sites"
    early.mkdir(parents=True)
    os.mkfifo(early / "fallback.j2")
    playbook = tmp_path / "pb.yml"
    expected = _ansible(playbook, returncode=0)
    output = tmp_path / "rendered.txt"
    assert output.read_text() == "selected template\n"
    output.unlink()
    assert _ansiroll(playbook, tmp_path, returncode=0) == expected
    assert output.read_text() == "selected template\n"


@pytest.mark.parametrize("prefix", ["templates/", "./templates/"])
def test_compile_dynamic_role_source_respects_explicit_templates_prefix(tmp_path, prefix):
    _write(tmp_path, {"pb.yml": """
- hosts: localhost
  gather_facts: false
  roles: [r]
""", "roles/r/tasks/main.yml": """
- set_fact: {selection: app}
- template: {src: "%s{{ selection }}.j2", dest: "rendered.txt"}
""" % prefix, "roles/r/templates/app.j2": "selected template\n"})
    (tmp_path / "roles/r/templates/templates/app.j2").mkdir(parents=True)
    playbook = tmp_path / "pb.yml"
    destination = tmp_path / "rendered.txt"
    skips_subdirectory = prefix == "templates/" and _CORE >= (2, 21)
    _ansible(playbook, returncode=0 if skips_subdirectory else 2)
    if skips_subdirectory:
        assert destination.read_text() == "selected template\n"
        destination.unlink()
    _ansiroll(playbook, tmp_path, returncode=0 if skips_subdirectory else 1)
    if skips_subdirectory:
        assert destination.read_text() == "selected template\n"


@pytest.mark.parametrize("directory_target", [False, True])
def test_compile_dynamic_role_source_selects_root_from_traversal_target(tmp_path, directory_target):
    _write(tmp_path, {"pb.yml": """
- hosts: localhost
  gather_facts: false
  roles: [r]
""", "roles/r/tasks/main.yml": """
- set_fact: {selection: link/../app}
- template: {src: "sites/{{ selection }}.j2", dest: "rendered.txt"}
""", "roles/r/templates/sites/other/app.j2": "earlier traversal target\n",
        "roles/r/sites/app.j2": "selected template\n"})
    (tmp_path / "roles/r/templates/sites/app.j2").mkdir()
    later = tmp_path / "roles/r/sites"
    (later / "other/branch").mkdir(parents=True)
    target = later / "other/app.j2"
    if directory_target:
        target.mkdir()
    else:
        target.write_text("later traversal target\n")
    (later / "link").symlink_to("other/branch", target_is_directory=True)

    playbook = tmp_path / "pb.yml"
    destination = tmp_path / "rendered.txt"
    expected = _ansible(playbook, returncode=0)
    assert destination.read_text() == "selected template\n"
    destination.unlink()
    assert _ansiroll(playbook, tmp_path, returncode=0) == expected
    assert destination.read_text() == "selected template\n"


@pytest.mark.parametrize("later_root", [False, True])
def test_compile_dynamic_role_source_uses_nonregular_traversal_target_without_baking_it(tmp_path, later_root):
    _write(tmp_path, {"pb.yml": """
- hosts: localhost
  gather_facts: false
  roles: [r]
""", "roles/r/tasks/main.yml": """
- set_fact: {selection: link/../app, direct: app}
- template: {src: "sites/{{ selection }}.j2", dest: "rendered.txt"}
- template: {src: "sites/{{ direct }}.j2", dest: "direct.txt"}
""", "roles/r/templates/sites/app.j2": "first template\n"})
    sites = tmp_path / ("templates/sites" if later_root else "roles/r/templates/sites")
    if later_root:
        _write(sites, {"app.j2": "later template\n"})
    (sites / "other/branch").mkdir(parents=True)
    (sites / "other/app.j2").symlink_to(os.devnull)
    (sites / "link").symlink_to("other/branch", target_is_directory=True)

    playbook = tmp_path / "pb.yml"
    destination = tmp_path / "rendered.txt"
    selected = "later template\n" if later_root else "first template\n"
    expected = _ansible(playbook, returncode=0)
    assert destination.read_text() == selected
    destination.unlink()
    direct = tmp_path / "direct.txt"
    assert direct.read_text() == "first template\n"
    direct.unlink()
    assert _ansiroll(playbook, tmp_path, returncode=0) == expected
    assert destination.read_text() == selected
    assert direct.read_text() == "first template\n"
    template = next(node for node in _task_nodes(_bundle_json((tmp_path / "compiled.py").read_text())[0]["tasks"])
                    if node.get("action", "").endswith("template"))
    assert "sites/other/app.j2" not in template["_baked"]


@pytest.mark.parametrize("traversed_type", ["directory", "socket"])
def test_compile_dynamic_role_source_copy_distinguishes_traversed_file_types(tmp_path, monkeypatch, traversed_type):
    destination = tmp_path / "output"
    _write(tmp_path, {"pb.yml": """
- hosts: localhost
  gather_facts: false
  roles: [r]
""", "roles/r/tasks/main.yml": """
- set_fact: {selection: link/../app}
- copy: {src: "sites/{{ selection }}.j2", dest: "%s/", local_follow: true}
""" % destination, "roles/r/sites/app.j2": "regular file at the normalized path\n",
        "roles/r/sites/copied-content.txt": "from the traversed directory\n"})
    (tmp_path / "roles/r/files/sites/app.j2").mkdir(parents=True)
    later = tmp_path / "roles/r/sites"
    (later / "other/branch").mkdir(parents=True)
    if traversed_type == "directory":
        (later / "other/app.j2").mkdir()
        (later / "other/app.j2/contents.txt").symlink_to("../../copied-content.txt")
    else:
        import socket

        with monkeypatch.context() as patch, socket.socket(socket.AF_UNIX) as source_socket:
            patch.chdir(later / "other")
            source_socket.bind("app.j2")
    (later / "link").symlink_to("other/branch", target_is_directory=True)

    playbook = tmp_path / "pb.yml"
    expected = _ansible(playbook, returncode=0)
    copied = destination / "app.j2"
    if traversed_type == "directory":
        contents = copied / "contents.txt"
        assert contents.read_text() == "from the traversed directory\n"
        contents.unlink()
        copied.rmdir()
        _ansiroll(playbook, tmp_path, returncode=1)
        assert not copied.exists()
    else:
        assert copied.read_text() == "regular file at the normalized path\n"
        copied.unlink()
        assert _ansiroll(playbook, tmp_path, returncode=0) == expected
        assert copied.read_text() == "regular file at the normalized path\n"


def test_compile_dynamic_role_source_uses_alias_suffix_targets_from_each_root(tmp_path):
    _write(tmp_path, {"pb.yml": """
- hosts: localhost
  gather_facts: false
  roles: [r]
""", "roles/r/tasks/main.yml": """
- set_fact: {selection: base/link/..}
- template: {src: "sites/{{ selection }}/live/app.j2", dest: "rendered.txt"}
""", "roles/r/templates/sites/first/app.j2": "earlier traversal target\n",
        "templates/sites/second/app.j2": "later traversal target\n",
        "templates/sites/base/live/app.j2": "selected template\n"})
    earlier = tmp_path / "roles/r/templates/sites"
    (earlier / "base/live/app.j2").mkdir(parents=True)
    (earlier / "other").mkdir()
    (earlier / "other/live").symlink_to("../first", target_is_directory=True)
    later = tmp_path / "templates/sites"
    (later / "other/branch").mkdir(parents=True)
    (later / "other/live").symlink_to("../second", target_is_directory=True)
    (later / "base/link").symlink_to("../other/branch", target_is_directory=True)

    playbook = tmp_path / "pb.yml"
    destination = tmp_path / "rendered.txt"
    expected = _ansible(playbook, returncode=0)
    assert destination.read_text() == "selected template\n"
    destination.unlink()
    assert _ansiroll(playbook, tmp_path, returncode=0) == expected
    assert destination.read_text() == "selected template\n"


@pytest.mark.parametrize("suffix", ["live", "prod/live", "keep/../prod/live"])
def test_compile_dynamic_role_source_retains_alias_traversal_dependencies(tmp_path, suffix):
    resolved_suffix = os.path.normpath(suffix)
    _write(tmp_path, {"pb.yml": """
- hosts: localhost
  gather_facts: false
  roles: [r]
""", "roles/r/tasks/main.yml": """
- set_fact: {selection: area/keep/..}
- template: {src: "sites/{{ selection }}/%s/app.j2", dest: "rendered.txt"}
""" % suffix, "roles/r/templates/sites/actual/app.j2": "selected template\n",
        "templates/sites/area/" + resolved_suffix + "/app.j2": "selected template\n",
        "roles/r/templates/sites/unrelated/app.j2": "unrelated template\n"})
    area = tmp_path / "roles/r/templates/sites/area"
    (area / "keep").mkdir(parents=True)
    if resolved_suffix == "prod/live":
        sites = area.parent
        (sites / "staging").mkdir()
        (area / "prod").symlink_to("../staging", target_is_directory=True)
        (sites / "staging/live").symlink_to("../actual", target_is_directory=True)
        _write(sites, {"private/app.j2": "unreachable template\n", "dev/keep.txt": "data\n"})
        (sites / "dev/live").symlink_to("../private", target_is_directory=True)
    else:
        (area / "live").symlink_to("../actual", target_is_directory=True)
    playbook = tmp_path / "pb.yml"

    _ansiroll(playbook, tmp_path, returncode=0)
    assert (tmp_path / "rendered.txt").read_text() == "selected template\n"
    template = next(node for node in _task_nodes(_bundle_json((tmp_path / "compiled.py").read_text())[0]["tasks"])
                    if node.get("action", "").endswith("template"))
    assert "sites/actual/app.j2" in template["_baked"]
    assert "sites/unrelated/app.j2" not in template["_baked"]
    assert "sites/private/app.j2" not in template["_baked"]


@pytest.mark.parametrize("earlier_has_branch", [False, True])
@pytest.mark.parametrize("walks_earlier_root", [False, True])
def test_compile_dynamic_role_source_checks_parent_traversal_per_root(tmp_path, earlier_has_branch, walks_earlier_root):
    prefix = "sites/" if walks_earlier_root else ""
    _write(tmp_path, {"pb.yml": """
- hosts: localhost
  gather_facts: false
  roles: [r]
""", "roles/r/tasks/main.yml": """
- set_fact: {selection: branch/../app}
- template: {src: "%s{{ selection }}.j2", dest: "rendered.txt"}
""" % prefix, "templates/" + prefix + "app.j2": "later template\n"})
    earlier = tmp_path / ("roles/r/templates/sites" if walks_earlier_root else "roles/r")
    (earlier / "app.j2").mkdir(parents=True)
    if earlier_has_branch:
        (earlier / "branch").mkdir()
    (tmp_path / "templates" / prefix / "branch").mkdir()

    playbook = tmp_path / "pb.yml"
    _ansible(playbook, returncode=2 if earlier_has_branch else 0)
    destination = tmp_path / "rendered.txt"
    if destination.exists():
        destination.unlink()
    _ansiroll(playbook, tmp_path, returncode=1 if earlier_has_branch else 0)
    if earlier_has_branch:
        assert not destination.exists()
    else:
        assert destination.read_text() == "later template\n"


@pytest.mark.parametrize("middle_has_branch", [False, True])
def test_compile_dynamic_role_source_continues_past_unreachable_candidates(tmp_path, middle_has_branch):
    _write(tmp_path, {"pb.yml": """
- hosts: localhost
  gather_facts: false
  roles: [r]
""", "roles/r/tasks/main.yml": """
- set_fact: {selection: branch/../app}
- template: {src: "sites/{{ selection }}.j2", dest: "rendered.txt"}
""", "roles/r/sites/app.j2": "middle template\n",
        "templates/sites/app.j2": "last template\n"})
    (tmp_path / "roles/r/templates/sites/app.j2").mkdir(parents=True)
    if middle_has_branch:
        (tmp_path / "roles/r/sites/branch").mkdir()
    (tmp_path / "templates/sites/branch").mkdir()

    playbook = tmp_path / "pb.yml"
    expected = _ansible(playbook, returncode=0)
    destination = tmp_path / "rendered.txt"
    expected_content = "middle template\n" if middle_has_branch else "last template\n"
    assert destination.read_text() == expected_content
    destination.unlink()
    assert _ansiroll(playbook, tmp_path, returncode=0) == expected
    assert destination.read_text() == expected_content


def test_compile_dynamic_role_source_checks_a_traversed_directory_without_normalized_input(tmp_path):
    _write(tmp_path, {"pb.yml": """
- hosts: localhost
  gather_facts: false
  roles: [r]
""", "roles/r/tasks/main.yml": """
- set_fact: {selection: link/../app}
- template: {src: "sites/{{ selection }}.j2", dest: "rendered.txt"}
""", "templates/sites/app.j2": "last template\n"})
    (tmp_path / "roles/r/templates/sites/app.j2").mkdir(parents=True)
    middle = tmp_path / "roles/r/sites"
    (middle / "nested/branch").mkdir(parents=True)
    (middle / "nested/app.j2").mkdir()
    (middle / "link").symlink_to("nested/branch", target_is_directory=True)
    last = tmp_path / "templates/sites"
    (last / "branch").mkdir()
    (last / "link").symlink_to("branch", target_is_directory=True)

    playbook = tmp_path / "pb.yml"
    _ansible(playbook, returncode=2)
    _ansiroll(playbook, tmp_path, returncode=1)
    assert not (tmp_path / "rendered.txt").exists()


@pytest.mark.parametrize("replacement", ["missing", "parent-file", "symlink-loop", "missing-on-recheck"])
def test_compile_dynamic_role_source_uses_later_file_after_concurrent_removal(tmp_path, monkeypatch, replacement):
    import errno
    from types import SimpleNamespace

    from ansiroll import loader

    _write(tmp_path, {"earlier/sites/app.j2": "removed\n", "later/sites/app.j2": "available\n"})
    earlier = tmp_path / "earlier/sites/app.j2"
    original_open = loader._open_role_source

    def open_source(path):
        if path == str(earlier):
            if replacement == "parent-file":
                earlier.parent.rename(tmp_path / "removed")
                earlier.parent.write_text("no longer a directory")
            else:
                earlier.unlink()
                if replacement == "symlink-loop":
                    earlier.symlink_to(earlier.name)
                elif replacement == "missing-on-recheck":
                    raise OSError(errno.ENXIO, os.strerror(errno.ENXIO), path)
        return original_open(path)

    roots = [(str(tmp_path / name), True) for name in ("earlier", "later")]
    monkeypatch.setattr(loader, "_search_dirs", lambda *args, **kwargs: roots)
    monkeypatch.setattr(loader, "_open_role_source", open_source)
    node = {}
    assert loader._bake_search_tree(node, SimpleNamespace(_role=object()), str(tmp_path), "templates",
                                    "sites/{{ selection }}.j2")
    assert node["_baked"] == {"sites/app.j2": "available\n"}


@pytest.mark.parametrize("earlier_has_branch", [False, True])
def test_compile_dynamic_role_source_can_bypass_an_unreadable_earlier_file(tmp_path, monkeypatch, earlier_has_branch):
    import errno
    from types import SimpleNamespace

    from ansiroll import loader
    from ansiroll.runtime import Runtime

    _write(tmp_path, {"earlier/sites/app.j2": "unreadable\n", "later/sites/app.j2": "available\n"})
    earlier = tmp_path / "earlier/sites/app.j2"
    (tmp_path / "later/sites/branch").mkdir()
    if earlier_has_branch:
        (earlier.parent / "branch").mkdir()
    original_open = loader._open_role_source

    def open_source(path):
        if path == str(earlier):
            raise PermissionError(errno.EACCES, os.strerror(errno.EACCES), path)
        return original_open(path)

    roots = [(str(tmp_path / name), True) for name in ("earlier", "later")]
    monkeypatch.setattr(loader, "_search_dirs", lambda *args, **kwargs: roots)
    monkeypatch.setattr(loader, "_open_role_source", open_source)
    node = {}
    assert loader._bake_search_tree(node, SimpleNamespace(_role=object()), str(tmp_path), "templates",
                                    "sites/{{ selection }}.j2")
    runtime = Runtime({}, "", {})
    direct = runtime._baked_source_key(node, "sites/app.j2")
    with pytest.raises(RuntimeError, match="Permission denied"):
        runtime._asset_text(node["_baked"][direct])
    traversed = runtime._baked_source_key(node, "sites/branch/../app.j2")
    if earlier_has_branch:
        with pytest.raises(RuntimeError, match="Permission denied"):
            runtime._asset_text(node["_baked"][traversed])
    else:
        assert node["_baked"][traversed] == "available\n"


@pytest.mark.parametrize("scenario", ["suffix_mismatch", "sibling_alias", "remote_redirect", "disappears", "chained"])
def test_compile_dynamic_role_source_retains_selectable_traversal_duplicates(tmp_path, monkeypatch, scenario):
    from types import SimpleNamespace

    from ansiroll import loader
    from ansiroll.runtime import Runtime

    disappears = scenario == "disappears"
    _write(tmp_path, {"earlier/sites/prod/app.j2": "first\n", "later/sites/prod/app.j2": "later\n"})
    later = tmp_path / "later/sites"
    if scenario == "chained":
        special = later / "prod/middle/other"
        alias = later / "prod/middle/link"
        target = special / "branch"
        (later / "prod/middle/branch").mkdir(parents=True)
        (later / "prod/link").symlink_to("middle/branch", target_is_directory=True)
    elif disappears:
        special = later / "prod/other"
        alias = later / "prod/link"
        target = special / "branch"
    elif scenario == "remote_redirect":
        special = later / "isolated/prod"
        alias = later / "elsewhere/from/link"
        alias.parent.mkdir(parents=True)
        target = later / "elsewhere/to/branch"
    elif scenario == "sibling_alias":
        special = later / "isolated/prod"
        alias = later / "link"
        target = later / "peer"
    else:
        special = later / "unrelated"
        alias = later / "link"
        target = special / "branch"
    special.mkdir(parents=True)
    target.mkdir(parents=True)
    (special / "app.j2").symlink_to(os.devnull)
    alias.symlink_to(target, target_is_directory=True)
    duplicate = later / "prod/app.j2"
    original_open = loader._open_role_source

    def open_source(path):
        if disappears and path == str(duplicate):
            duplicate.unlink()
        return original_open(path)

    roots = [(str(tmp_path / name), True) for name in ("earlier", "later")]
    monkeypatch.setattr(loader, "_search_dirs", lambda *args, **kwargs: roots)
    monkeypatch.setattr(loader, "_open_role_source", open_source)
    node = {}
    source = ("sites/{{ selection }}.j2" if scenario in ("disappears", "chained")
              else "sites/{{ selection }}/prod/app.j2")
    assert loader._bake_search_tree(node, SimpleNamespace(_role=object()), str(tmp_path), "templates", source)
    assert node["_baked"]["sites/prod/app.j2"] == "first\n"
    if disappears:
        assert "later\n" not in node["_baked"].values()
    else:
        # Each route is absent from the earlier root, even when the linked
        # special entry itself can't select the duplicate.
        route = {
            "chained": "sites/prod/link/../link/../app.j2",
            "suffix_mismatch": "sites/unrelated/../prod/app.j2",
            "sibling_alias": "sites/peer/../prod/app.j2",
            "remote_redirect": "sites/elsewhere/../prod/app.j2",
        }[scenario]
        key = Runtime._baked_source_key(node, route)
        assert node["_baked"][key] == "later\n"
    assert duplicate.exists() is not disappears


@pytest.mark.parametrize("skipped_middle", [False, True])
def test_compile_dynamic_role_source_does_not_mark_shadowed_archive_live(tmp_path, monkeypatch, skipped_middle):
    from types import SimpleNamespace

    from ansiroll import loader

    _write(tmp_path, {"earlier/app.zip": "earlier archive", "later/app.zip": "shadowed archive"})
    for name in ("earlier", "later"):
        (tmp_path / name / "branch").mkdir()
    roots = [(str(tmp_path / name), True) for name in ("earlier", "later")]
    if skipped_middle:
        _write(tmp_path, {"middle/app.zip": "skipped archive"})
        roots.insert(1, (str(tmp_path / "middle"), False))
    monkeypatch.setattr(loader, "_search_dirs", lambda *args, **kwargs: roots)
    task = {"action": "unarchive"}
    assert loader._bake_search_tree(task, SimpleNamespace(_role=object()), str(tmp_path), "files",
                                    "{{ selection }}.zip")

    assert task["_baked"]["app.zip"] == "earlier archive"
    assert "shadowed archive" not in task["_baked"].values()
    assert task["_baked_tree_traversal"][-1][4] == {}
    if skipped_middle:
        assert task["_baked_tree_traversal"][1][4] == {"app.zip": None}
    assert not task["_baked_role_live_archive"]


def test_compile_dynamic_archive_ignores_lookup_placeholders_outside_a_fixed_head(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from ansiroll import loader

    _write(tmp_path, {"files/prod-ready.tar": "selected fixture", "files/scratch.tar": "unrelated fixture"})
    monkeypatch.setattr(loader, "_search_dirs", lambda *args, **kwargs: [(str(tmp_path / "files"), True)])
    task = {"action": "unarchive"}
    assert loader._bake_search_tree(task, SimpleNamespace(_role=object()), str(tmp_path), "files",
                                    "prod-{{ name }}.tar")
    assert task["_baked"] == {"prod-ready.tar": "selected fixture"}
    assert task["_baked_tree_traversal"][0][4]["scratch.tar"] is None
    assert not task["_baked_role_live_archive"]


@pytest.mark.parametrize("case", [
    "missing", "present", "blocked", "nested", "fixed-head", "fixed-tail", "literal-parent", "chained", "raw-directory",
])
def test_compile_dynamic_archive_accounts_for_normalized_live_payload(tmp_path, monkeypatch, case):
    from ansible.parsing.dataloader import DataLoader

    from ansiroll import loader
    from ansiroll.runtime import Runtime

    root = tmp_path / "files"
    nested = "archives/" if case in ("nested", "fixed-tail") else ""
    alias = "prod-link" if case == "fixed-head" else "link"
    raw_file = root / ("other/" + nested + "app.zip")
    normalized_file = root / (nested + "app.zip")
    if case == "raw-directory":
        _write(root, {"retained.zip": "control fixture"})
        raw_file.mkdir(parents=True)
    else:
        _write(root, {"other/" + nested + "app.zip": "raw fixture"})
    (root / "other/pivot").mkdir()
    if case == "chained":
        (root / "first/pivot").mkdir(parents=True)
        (root / alias).symlink_to("first/pivot", target_is_directory=True)
        (root / "first/second").symlink_to("../other/pivot", target_is_directory=True)
        raw_head = alias + "/../second/../"
    else:
        (root / alias).symlink_to("other/pivot", target_is_directory=True)
        raw_head = alias + "/../"
    if case == "present":
        normalized_file.write_text("normalized fixture")
    elif case == "blocked":
        normalized_file.mkdir()

    source = raw_head + nested + "app.zip"
    expression = {
        "fixed-head": "prod-{{ name }}.zip",
        "fixed-tail": "{{ name }}/archives/app.zip",
        "literal-parent": "link/../{{ name }}.zip",
    }.get(case, "{{ name }}.zip")
    native = DataLoader()
    native.set_basedir(str(tmp_path))
    lookup = native.path_dwim_relative_stack([str(root)], "files", source)
    assert os.path.realpath(lookup) == str(raw_file)
    assert native.path_dwim(lookup) == str(normalized_file)

    monkeypatch.setattr(loader, "_search_dirs", lambda *args, **kwargs: [(str(root), True)])
    task = {"action": "unarchive", "runtime_id": "archive-fixture"}
    assert loader._bake_search_tree(task, SimpleNamespace(_role=object()), str(tmp_path), "files", expression)
    if case == "raw-directory":
        assert task["_baked"]["retained.zip"] == "control fixture"
    else:
        assert task["_baked"]["other/" + nested + "app.zip"] == "raw fixture"
    if case == "present":
        assert task["_baked"][Runtime._baked_source_key(task, source)] == "normalized fixture"
    elif case == "blocked":
        assert Runtime._baked_source_key(task, source) is None
    else:
        assert Runtime._baked_source_key(task, source) == "\0live"
        normalized_file.parent.mkdir(parents=True, exist_ok=True)
        normalized_file.write_bytes(b"runtime fixture")

        def controller_source(path, task_id):
            assert (path, task_id) == (source, "archive-fixture")
            return {"data": normalized_file.read_bytes()}

        runtime = Runtime({}, "", {})
        runtime.controller_source_fn = controller_source
        assert runtime._baked_module_source(task, {"src": source}) == b"runtime fixture"
    assert task["_baked_role_live_archive"] is (case not in ("blocked", "present"))


@pytest.mark.parametrize("layout", ["dense-roots", "dense-children", "dense-endpoints", "dense-physical"])
def test_omitted_role_route_metadata_stays_bounded(tmp_path, monkeypatch, layout):
    from ansiroll import loader
    from ansiroll.runtime import Runtime

    limit = 4096
    root = str(tmp_path)
    if layout == "dense-roots":
        omitted = {".hidden-%d" % i: False for i in range(limit + 1)}
        supplied = {}
        raw = ".hidden-4096/../app.zip"
    elif layout == "dense-children":
        omitted = {".scratch": False}
        supplied = {".scratch": (["child-%d" % i for i in range(limit + 1)], set(), [], {})}
        raw = ".scratch/child-4096/../../app.zip"
    else:
        target = tmp_path / "target/nested"
        target.mkdir(parents=True)
        (tmp_path / ".scratch").symlink_to(target, target_is_directory=True)
        omitted = {".scratch": True}
        supplied = {"target/nested": ([], set(), [], {})}
        if layout == "dense-endpoints":
            supplied["target/nested"] = ([], set(), ["app-%d.zip" % i for i in range(limit + 1)], {})
            monkeypatch.setattr(loader, "_role_source_mode", lambda path: stat.S_IFREG)
            raw = ".scratch/app-4096.zip"
        else:
            supplied["target"] = (["child-%d" % i for i in range(limit // 2 + 1)], set(), [], {})
            raw = ".scratch/../child-2048/../app.zip"

    def list_directory(path, cache, **kwargs):
        return supplied.get(os.path.relpath(path, root))

    monkeypatch.setattr(loader, "_visible_role_directory", list_directory)
    markers, _, _, aliases = loader._omitted_role_route_markers(
        root, omitted, {"app.zip"}, (root,), {}, lambda *_: True, lambda _: True)
    assert len(markers) + len(aliases) <= limit
    assert Runtime._baked_role_path(raw.split("/"), markers, aliases) == "\0live"
    assert Runtime._baked_role_path(["branch", "..", "app.zip"], markers | {"branch"}, aliases) == "app.zip"


@pytest.mark.parametrize("omitted", [False, True])
def test_compile_dynamic_archive_keeps_reachable_live_lookup(tmp_path, monkeypatch, omitted):
    from types import SimpleNamespace

    from ansiroll import loader
    from ansiroll.runtime import Runtime

    parent = ".scratch/" if omitted else ""
    _write(tmp_path, {"early/" + parent + "app.zip": "early fixture", "late/app.zip": "later fixture"})
    (tmp_path / "early" / parent / "branch").mkdir()
    roots = [(str(tmp_path / "early"), False), (str(tmp_path / "late"), True)]
    monkeypatch.setattr(loader, "_search_dirs", lambda *args, **kwargs: roots)
    task = {"action": "unarchive"}
    assert loader._bake_search_tree(task, SimpleNamespace(_role=object()), str(tmp_path), "files", "{{ name }}.zip")
    assert Runtime._baked_source_key(task, parent + "branch/../app.zip") == "\0live"
    assert task["_baked_role_live_archive"]


@pytest.mark.parametrize("early_branch", [False, True])
@pytest.mark.parametrize("layout", ["directory", "link", "empty-link", "outside-link"])
def test_compile_dynamic_archive_reaches_omitted_endpoint_after_visible_cancellation(
        tmp_path, monkeypatch, early_branch, layout):
    from types import SimpleNamespace

    from ansiroll import loader
    from ansiroll.runtime import Runtime

    early, late = tmp_path / "early", tmp_path / "late"
    if layout == "directory":
        _write(early, {".scratch/app.zip": "early fixture"})
    else:
        target = tmp_path / "outside" if layout == "outside-link" else early / "target"
        target.mkdir(parents=True)
        early.mkdir(exist_ok=True)
        (early / ".scratch").symlink_to(target, target_is_directory=True)
        if layout != "empty-link":
            _write(target, {"app.zip": "early fixture"})
    _write(late, {".scratch/app.zip": "later fixture"})
    (late / "branch").mkdir()
    if early_branch:
        (early / "branch").mkdir()
    roots = [(str(early), False), (str(late), True)]
    monkeypatch.setattr(loader, "_search_dirs", lambda *args, **kwargs: roots)
    monkeypatch.setattr(loader, "_role_source_roots", lambda *args: (str(early), str(late)))
    task = {"action": "unarchive"}
    assert loader._bake_search_tree(task, SimpleNamespace(_role=object()), str(tmp_path), "files", "{{ name }}.zip")

    key = Runtime._baked_source_key(task, "branch/../.scratch/app.zip")
    if early_branch and layout != "empty-link":
        assert key == "\0live"
    else:
        assert task["_baked"][key] == "later fixture"
    assert task["_baked_role_live_archive"] is (layout != "empty-link")
    assert "early fixture" not in task["_baked"].values()


def test_compile_dynamic_archive_preserves_live_only_omitted_link_endpoints(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from ansiroll import loader
    from ansiroll.runtime import Runtime

    early, late = tmp_path / "early", tmp_path / "late"
    _write(early, {"target/.other.zip": "early fixture"})
    _write(late, {"app.zip": "later fixture"})
    (early / ".scratch").symlink_to("target", target_is_directory=True)
    roots = [(str(early), False), (str(late), True)]
    monkeypatch.setattr(loader, "_search_dirs", lambda *args, **kwargs: roots)
    task = {"action": "unarchive"}
    assert loader._bake_search_tree(task, SimpleNamespace(_role=object()), str(tmp_path), "files", "{{ name }}.zip")
    assert Runtime._baked_source_key(task, ".scratch/../.scratch/.other.zip") == "\0live"
    assert task["_baked_role_live_archive"]
    assert "early fixture" not in task["_baked"].values()


@pytest.mark.parametrize("suffix", ["app.zip", "sibling/../app.zip"])
@pytest.mark.parametrize("layout", [
    "missing", "present", "unreadable", "outside", "dangling", "linked", "unreadable-link", "outside-link",
    "dangling-intermediate", "unreadable-intermediate", "outside-intermediate", "file-intermediate",
])
def test_compile_dynamic_archive_follows_physical_parent_of_omitted_symlink(
        tmp_path, monkeypatch, suffix, layout):
    import json
    from types import SimpleNamespace

    from ansible.parsing.dataloader import DataLoader

    from ansiroll import loader
    from ansiroll.runtime import Runtime

    early, late = tmp_path / "early", tmp_path / "late"
    target = tmp_path / "outside" if layout == "outside" else early / "target"
    (target / "nested").mkdir(parents=True)
    (target / "sibling").mkdir()
    (early / "branch").mkdir(parents=True)
    (early / ".scratch").symlink_to(target / "nested", target_is_directory=True)
    (late / ".scratch").mkdir(parents=True)
    (late / "branch").mkdir()
    (late / "sibling").mkdir()
    _write(late, {"app.zip": "later fixture"})
    _write(target, {".private-directory/entry.zip": "omitted fixture"})
    if layout == "present":
        _write(target, {"app.zip": "early fixture"})
    if layout in ("dangling", "linked", "unreadable-link", "outside-link"):
        endpoint = target / "app.zip"
        link_target = tmp_path / "missing.zip" if layout == "outside-link" else target / "linked.zip"
        endpoint.symlink_to(link_target)
        if layout == "linked":
            _write(target, {"linked.zip": "early fixture"})
    if layout.endswith("-intermediate"):
        endpoint = target / "dead"
        link_target = tmp_path / "missing" if layout == "outside-intermediate" else target / "missing"
        if layout == "file-intermediate":
            link_target.write_text("ordinary file")
        endpoint.symlink_to(link_target, target_is_directory=layout != "file-intermediate")
        (late / "dead").mkdir()
        suffix = "dead/../" + suffix
    if layout == "unreadable":
        list_directory = loader._visible_role_directory

        def list_visible(path, cache, **kwargs):
            return None if path == str(target) else list_directory(path, cache, **kwargs)

        monkeypatch.setattr(loader, "_visible_role_directory", list_visible)
    source = "branch/../.scratch/../" + suffix
    native = DataLoader()
    native.set_basedir(str(tmp_path))
    selected = native.path_dwim_relative_stack([str(early), str(late)], "files", source)
    expected = target / "app.zip" if layout == "present" else late / "app.zip"
    if layout == "linked":
        expected = link_target
    assert os.path.realpath(selected) == str(expected)

    if layout in ("unreadable-link", "unreadable-intermediate"):
        original_stat = os.stat

        def stat(path, *args, **kwargs):
            if path == str(endpoint):
                raise PermissionError(path)
            return original_stat(path, *args, **kwargs)

        monkeypatch.setattr(loader.os, "stat", stat)

    roots = [(str(early), False), (str(late), True)]
    monkeypatch.setattr(loader, "_search_dirs", lambda *args, **kwargs: roots)
    task = {"action": "unarchive", "runtime_id": "archive-fixture"}
    assert loader._bake_search_tree(task, SimpleNamespace(_role=object()), str(tmp_path), "files", "{{ name }}.zip")
    task = json.loads(json.dumps(task))
    if layout in ("missing", "dangling", "dangling-intermediate", "file-intermediate"):
        runtime = Runtime({}, "", {}, native_only=True)

        def fail_live_read(*args, **kwargs):
            pytest.fail("a verified missing endpoint must not require a controller read")

        runtime.controller_source_fn = fail_live_read
        assert runtime._baked_module_source(task, {"src": source}) == b"later fixture"
    else:
        assert Runtime._baked_source_key(task, source) == "\0live"
        assert task["_baked_role_live_archive"]
    assert "early fixture" not in task["_baked"].values()
    assert "omitted fixture" not in task["_baked"].values()
    assert ".private-directory" not in json.dumps(task["_baked_tree_traversal"][0])


@pytest.mark.parametrize("suffix_dir", [None, "unrelated/fixed", "reachable"])
@pytest.mark.parametrize("omitted", [False, True])
def test_compile_dynamic_archive_ignores_live_placeholder_without_required_suffix(
        tmp_path, monkeypatch, suffix_dir, omitted):
    from types import SimpleNamespace

    from ansiroll import loader
    from ansiroll.runtime import Runtime

    early, late = tmp_path / "early", tmp_path / "late"
    parent = ".scratch/" if omitted else ""
    _write(early, {parent + "app.zip": "early fixture"})
    _write(late, {parent + "app.zip": "later fixture"})
    for root in (early, late):
        (root / "prefix-branch").mkdir()
    (late / parent / "fixed").mkdir()
    if suffix_dir is not None:
        directory = parent + "fixed" if suffix_dir == "reachable" else suffix_dir
        (early / directory).mkdir(parents=True)
    roots = [(str(early), False), (str(late), True)]
    monkeypatch.setattr(loader, "_search_dirs", lambda *args, **kwargs: roots)
    task = {"action": "unarchive"}
    assert loader._bake_search_tree(task, SimpleNamespace(_role=object()), str(tmp_path), "files",
                                    "prefix-{{ name }}/fixed/../app.zip")

    key = Runtime._baked_source_key(task, "prefix-branch/../" + parent + "fixed/../app.zip")
    if suffix_dir == "reachable":
        assert key == "\0live"
        assert task["_baked_role_live_archive"]
    else:
        assert task["_baked"][key] == "later fixture"
        assert not task["_baked_role_live_archive"]


def test_compile_dynamic_role_source_retains_earlier_duplicate_after_later_blocker(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from ansiroll import loader
    from ansiroll.runtime import Runtime

    _write(tmp_path, {
        "first/sites/app.j2": "shared template\n",
        "second/sites/app.j2": "shared template\n",
        "last/sites/app.j2": "last template\n",
    })
    (tmp_path / "second/sites/branch").mkdir()
    (tmp_path / "blocked/sites/app.j2").mkdir(parents=True)
    last = tmp_path / "last/sites"
    (last / "other/branch").mkdir(parents=True)
    (last / "other/app.j2").symlink_to(os.devnull)
    (last / "link").symlink_to("other/branch", target_is_directory=True)

    roots = [(str(tmp_path / name), True) for name in ("first", "second", "blocked", "last")]
    monkeypatch.setattr(loader, "_search_dirs", lambda *args, **kwargs: roots)
    node = {}
    assert loader._bake_search_tree(node, SimpleNamespace(_role=object()), str(tmp_path), "templates",
                                    "sites/{{ selection }}.j2")
    direct = Runtime._baked_source_key(node, "sites/app.j2")
    traversed = Runtime._baked_source_key(node, "sites/branch/../app.j2")
    assert node["_baked_meta"][direct]["fullpath"] == str(tmp_path / "first/sites/app.j2")
    assert node["_baked_meta"][traversed]["fullpath"] == str(tmp_path / "second/sites/app.j2")
    assert node["_baked"][traversed] == "shared template\n"


@pytest.mark.parametrize(("tail", "required_dir_exists", "retains_duplicate"), [
    ("missing/../prod/app.j2", False, False),
    ("missing/../prod/app.j2", True, True),
    ("../prod/app.j2", False, True),
    ("/prod//app.j2", False, True),
])
def test_compile_dynamic_role_source_checks_literal_traversal_before_retaining_duplicates(
        tmp_path, monkeypatch, tail, required_dir_exists, retains_duplicate):
    from types import SimpleNamespace

    from ansiroll import loader
    from ansiroll.runtime import Runtime

    _write(tmp_path, {"earlier/sites/prod/app.j2": "first\n", "later/sites/prod/app.j2": "later\n"})
    later = tmp_path / "later/sites"
    (later / "other/branch").mkdir(parents=True)
    (later / "other/prod").mkdir()
    (later / "other/prod/app.j2").symlink_to(os.devnull)
    (later / "link").symlink_to("other/branch", target_is_directory=True)
    if required_dir_exists:
        (later / "other/missing").mkdir()

    roots = [(str(tmp_path / name), True) for name in ("earlier", "later")]
    monkeypatch.setattr(loader, "_search_dirs", lambda *args, **kwargs: roots)
    node = {}
    source = "sites/{{ selection }}/" + tail
    assert loader._bake_search_tree(node, SimpleNamespace(_role=object()), str(tmp_path), "templates", source)
    assert ("later\n" in node["_baked"].values()) is retains_duplicate
    if retains_duplicate:
        traversal = "sites/link/" + (tail if tail.startswith("../") else "../" + tail)
        key = Runtime._baked_source_key(node, traversal)
        assert node["_baked"][key] == "later\n"


def test_compile_dynamic_role_source_uses_later_file_when_candidate_disappears_after_stat(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from ansible.parsing.dataloader import DataLoader

    from ansiroll import loader
    from ansiroll.runtime import Runtime

    _write(tmp_path, {"earlier/sites/app.j2": "removed\n", "later/sites/app.j2": "available\n"})
    earlier = tmp_path / "earlier/sites/app.j2"
    original_stat = os.stat

    def stat_then_remove(path, *args, **kwargs):
        info = original_stat(path, *args, **kwargs)
        if path == str(earlier):
            earlier.unlink()
        return info

    roots = [(str(tmp_path / name), True) for name in ("earlier", "later")]
    monkeypatch.setattr(loader, "_search_dirs", lambda *args, **kwargs: roots)
    task = SimpleNamespace(_role=object(), _loader=DataLoader(), get_search_path=lambda: [base for base, _ in roots])
    with monkeypatch.context() as patch:
        patch.setattr(os, "stat", stat_then_remove)
        node = {}
        assert loader._bake_search_tree(node, task, str(tmp_path), "templates", "sites/{{ selection }}.j2")
    assert not earlier.exists()
    key = Runtime._baked_source_key(node, "sites/app.j2")
    assert node["_baked"][key] == "available\n"


@pytest.mark.parametrize("replace_with_file", [False, True])
def test_compile_dynamic_role_source_rechecks_walked_directory(tmp_path, monkeypatch, replace_with_file):
    from types import SimpleNamespace

    from ansible.parsing.dataloader import DataLoader

    from ansiroll import loader
    from ansiroll.runtime import Runtime

    _write(tmp_path, {"later/sites/app.j2": "later file\n"})
    earlier = tmp_path / "earlier/sites/app.j2"
    earlier.mkdir(parents=True)
    original_walk = os.walk

    def walk_then_replace(path, *args, **kwargs):
        for directory, dirs, files in original_walk(path, *args, **kwargs):
            if directory == str(earlier.parent) and earlier.name in dirs and earlier.is_dir():
                earlier.rmdir()
                if replace_with_file:
                    earlier.write_text("replacement file\n")
            yield directory, dirs, files

    roots = [(str(tmp_path / name), True) for name in ("earlier", "later")]
    task = SimpleNamespace(_role=object(), _loader=DataLoader(), get_search_path=lambda: [base for base, _ in roots])
    monkeypatch.setattr(loader, "_search_dirs", lambda *args, **kwargs: roots)
    with monkeypatch.context() as patch:
        patch.setattr(os, "walk", walk_then_replace)
        node = {}
        assert loader._bake_search_tree(node, task, str(tmp_path), "templates", "sites/{{ selection }}.j2")
    key = Runtime._baked_source_key(node, "sites/app.j2")
    assert node["_baked"][key] == ("replacement file\n" if replace_with_file else "later file\n")


@pytest.mark.parametrize("leased_source_exists_at_runtime", [False, True])
def test_compile_dynamic_role_source_defers_lease_errors(tmp_path, monkeypatch, leased_source_exists_at_runtime):
    from ansiroll import loader

    _write(tmp_path, {"pb.yml": """
- hosts: localhost
  gather_facts: false
  roles: [r]
""", "roles/r/tasks/main.yml": """
- template: {src: "sites/{{ selection }}/keep/../templates/app.j2", dest: "rendered.txt"}
""", "roles/r/templates/sites/prod/templates/app.j2": "usable template\n",
        "roles/r/templates/sites/notes/templates/app.j2": "leased template\n"})
    sites = tmp_path / "roles/r/templates/sites"
    (sites / "prod/keep").mkdir()
    if leased_source_exists_at_runtime:
        (sites / "notes/keep").mkdir()
    leased = str(sites / "notes/templates/app.j2")
    original_open = loader._open_role_source

    def open_source(path):
        if path == leased:
            raise loader._RoleSourceLeaseError("write lease is active")
        return original_open(path)

    monkeypatch.setattr(loader, "_open_role_source", open_source)
    source, _manifest = compile_playbook(str(tmp_path / "pb.yml"))
    artifact = tmp_path / "compiled.py"
    artifact.write_text(source)

    result = subprocess.run([sys.executable, str(artifact)], cwd=tmp_path, capture_output=True, text=True,
                            env=dict(_env(), ANSIROLL_EXTRA_VARS='{"selection":"prod"}'), timeout=15)
    assert result.returncode == 0, result.stdout + result.stderr
    assert (tmp_path / "rendered.txt").read_text() == "usable template\n"

    result = subprocess.run([sys.executable, str(artifact)], cwd=tmp_path, capture_output=True, text=True,
                            env=dict(_env(), ANSIROLL_EXTRA_VARS='{"selection":"notes"}'), timeout=15)
    assert result.returncode == 1, result.stdout + result.stderr
    expected = "write lease is active" if leased_source_exists_at_runtime else "was not baked"
    assert expected in result.stdout + result.stderr


@pytest.mark.parametrize("remote_src", ["true", "yes", "'1'"])
def test_copy_remote_src_reads_target_at_runtime(tmp_path, remote_src):
    src = tmp_path / "remote.txt"
    dest = tmp_path / "dest.txt"
    _write(tmp_path, {"pb.yml": """
- hosts: localhost
  gather_facts: false
  tasks:
    - copy: src=%s dest=%s remote_src=%s
    - debug: msg="{{ lookup('file', '%s') }}"
""" % (src, dest, remote_src, dest)})
    src.write_text("AT_COMPILE\n")
    compiled = tmp_path / "compiled.py"
    proc = subprocess.run(
        [sys.executable, "-m", "ansiroll.cli", "compile", str(tmp_path / "pb.yml"),
         "-o", str(compiled)], cwd=ROOT, env=_env(), capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr
    src.write_text("ON_TARGET\n")
    run = subprocess.run([sys.executable, str(compiled)], env=_env(),
                         capture_output=True, text=True)
    got = _summary(run.stdout)
    dest.unlink()
    assert got == _ansible(tmp_path / "pb.yml")
    assert got[0] == ["ON_TARGET"]


def test_unarchive_remote_src_key_value_is_not_baked(tmp_path):
    _write(tmp_path, {"pb.yml": """
- hosts: localhost
  gather_facts: false
  tasks:
    - unarchive: src=/nonexistent/a.tgz dest=/tmp remote_src=yes
"""})
    _source, manifest = compile_playbook(str(tmp_path / "pb.yml"))
    assert manifest["fallback_tasks"] == []


def test_recursive_include_tasks_and_include_role(tmp_path):
    _write(tmp_path, {"pb.yml": """
- hosts: localhost
  gather_facts: false
  vars: {n: 0, m: 0}
  tasks:
    - include_tasks: rec.yml
    - include_role: name=rr
""", "rec.yml": """
- debug: msg="depth {{ n }}"
- set_fact: n="{{ n|int + 1 }}"
- include_tasks: rec.yml
  when: n|int < 3
""", "roles/rr/tasks/main.yml": """
- debug: msg="role depth {{ m }}"
- set_fact: m="{{ m|int + 1 }}"
- include_role: name=rr
  when: m|int < 2
"""})
    expected = _ansible(tmp_path / "pb.yml")
    assert expected[0] == ["depth 0", "depth 1", "depth 2", "role depth 0", "role depth 1"]
    assert _ansiroll(tmp_path / "pb.yml", tmp_path) == expected


def test_generated_agent_finishes_deep_recursive_include(tmp_path):
    _write(tmp_path, {"pb.yml": """
- hosts: localhost
  gather_facts: false
  vars: {iterations: 0}
  tasks:
    - include_tasks: count.yml
    - debug: msg="Completed {{ iterations }} iterations"
""", "count.yml": """
- set_fact: {iterations: "{{ iterations | int + 1 }}"}
- include_tasks: count.yml
  when: iterations | int < 425
"""})
    messages, recap = _ansiroll(tmp_path / "pb.yml", tmp_path, returncode=0)
    assert messages == ["Completed 425 iterations"]
    assert recap == (851, 0, 0, 0, 1, 0, 0)


def test_recursive_include_failure_unwinds_nested_blocks(tmp_path):
    _write(tmp_path, {"pb.yml": """
- hosts: localhost
  gather_facts: false
  vars: {iterations: 0}
  tasks:
    - block:
        - block:
            - include_tasks: count.yml
          rescue:
            - debug: msg="inner rescue"
          always:
            - debug: msg="inner always"
      always:
        - debug: msg="outer always"
    - debug: msg="Completed {{ iterations }} iterations"
""", "count.yml": """
- set_fact: {iterations: "{{ iterations | int + 1 }}"}
- include_tasks: count.yml
  when: iterations | int < 12
- name: stop
  fail: msg="at iteration {{ iterations }}"
"""})
    playbook = tmp_path / "pb.yml"
    expected = _ansible(playbook, returncode=0)
    assert expected[0] == [
        "inner rescue", "inner always", "outer always",
        "Completed 12 iterations",
    ]
    assert _ansiroll(playbook, tmp_path, returncode=0) == expected
    assert _ansible(playbook, strategy="ansiroll.core.ansiroll", returncode=0) == expected


@pytest.mark.parametrize("include", [
    "- include_tasks: ./rec.yml\n",
    '- include_tasks: "{{ selected_file }}"\n  vars: {selected_file: rec.yml}\n',
])
def test_recursive_include_reuses_stable_search_context(tmp_path, include):
    playbook = tmp_path / "pb.yml"
    _write(tmp_path, {"pb.yml": """
- hosts: localhost
  gather_facts: false
  vars: {depth: 0}
  tasks:
""" + "".join("    " + line for line in include.splitlines(keepends=True)),
        "rec.yml": """
- debug: msg="depth {{ depth }}"
- set_fact: depth="{{ depth | int + 1 }}"
""" + include + "  when: depth | int < 34\n"})
    expected = _ansible(playbook)
    assert expected[0] == ["depth %d" % depth for depth in range(34)]
    source, manifest = compile_playbook(str(playbook))
    assert manifest["fallback_tasks"] == []
    assert any(node.get("tasks_ref") for node in _task_nodes(_bundle_json(source)[0]["tasks"]))
    assert _ansiroll(playbook, tmp_path) == expected
    assert _ansible(playbook, strategy="ansiroll.core.ansiroll") == expected


def test_constant_recursive_include_with_sibling(tmp_path):
    _write(tmp_path, {"pb.yml": """
- hosts: localhost
  gather_facts: false
  vars: {depth: 0}
  tasks:
    - include_tasks: "{{ 'rec.yml' }}"
""", "rec.yml": """
- include_tasks: leaf.yml
- set_fact: depth="{{ depth | int + 1 }}"
- include_tasks: "{{ 'rec.yml' }}"
  when: depth | int < 34
""", "leaf.yml": '- debug: msg="depth {{ depth }}"\n'})
    playbook = tmp_path / "pb.yml"
    expected = _ansible(playbook)
    assert expected[0] == ["depth %d" % depth for depth in range(34)]
    assert compile_playbook(str(playbook))[1]["fallback_tasks"] == []
    assert _ansiroll(playbook, tmp_path) == expected
    assert _ansible(playbook, strategy="ansiroll.core.ansiroll") == expected


def test_recursive_include_preserves_ancestry_for_rebound_sibling(tmp_path):
    _write(tmp_path, {"pb.yml": """
- hosts: localhost
  gather_facts: false
  vars: {depth: 0, selected_file: rec.yml}
  tasks:
    - include_tasks: "{{ selected_file }}"
""", "rec.yml": """
- set_fact: depth="{{ depth | int + 1 }}"
- include_tasks: "{{ selected_file }}"
  when: depth | int < 3
- include_tasks: leaf.yml
  vars: {selected_file: sub/rec.yml}
  when: depth | int == 3
""", "sub/sub/leaf.yml": "- debug: msg=REBOUND\n"})
    # Retain the compiler's search ancestry when a child rebinds a template.
    source, _manifest = compile_playbook(str(tmp_path / "pb.yml"))
    nodes = list(_task_nodes(_bundle_json(source)[0]["tasks"]))
    recursively_included = [node for node in nodes if node.get("file") == "rec.yml"]
    assert len(recursively_included) >= 3
    assert all(not node.get("tasks_ref") for node in recursively_included[:3])
    assert any(node.get("args", {}).get("msg") == "REBOUND" for node in nodes)


def test_recursive_include_keeps_symlink_alias_directory(tmp_path):
    _write(tmp_path, {"pb.yml": """
- hosts: localhost
  gather_facts: false
  vars: {depth: 0}
  tasks:
    - include_tasks: left/shared.yml
""", "shared.yml": """
- include_tasks: leaf.yml
- set_fact: depth="{{ depth | int + 1 }}"
- include_tasks: "%s"
  when: depth | int < 2
""" % (tmp_path / "right" / "shared.yml"),
        "left/leaf.yml": "- debug: msg=LEFT\n",
        "right/leaf.yml": "- debug: msg=RIGHT\n"})
    for side in ("left", "right"):
        (tmp_path / side / "shared.yml").symlink_to("../shared.yml")
    playbook = tmp_path / "pb.yml"
    expected = _ansible(playbook)
    assert expected[0] == ["LEFT", "RIGHT"]
    assert _ansiroll(playbook, tmp_path) == expected


def test_recursive_include_keeps_inherited_search_directories(tmp_path):
    right = tmp_path / "roles/r/tasks/right/prefix.yml"
    _write(tmp_path, {"pb.yml": """
- hosts: localhost
  gather_facts: false
  vars: {depth: 0}
  roles: [r]
""", "roles/r/tasks/main.yml": "- include_tasks: left/prefix.yml\n",
        "roles/r/tasks/left/prefix.yml": "- include_tasks: shared.yml\n",
        "roles/r/tasks/right/prefix.yml": "- include_tasks: shared.yml\n",
        "roles/r/tasks/left/leaf.yml": "- debug: msg=LEFT\n",
        "roles/r/tasks/right/leaf.yml": "- debug: msg=RIGHT\n",
        "roles/r/tasks/shared.yml": """
- include_tasks: leaf.yml
- set_fact: depth="{{ depth | int + 1 }}"
- include_tasks: "%s"
  when: depth | int < 3
""" % right})
    playbook = tmp_path / "pb.yml"
    expected = _ansible(playbook)
    assert expected[0] == ["LEFT", "RIGHT", "RIGHT"]
    source, manifest = compile_playbook(str(playbook))
    assert manifest["fallback_tasks"] == []
    assert any(node.get("tasks_ref") for node in _task_nodes(_bundle_json(source)[0]["tasks"]))
    assert _ansiroll(playbook, tmp_path) == expected


def test_include_role_resolves_from_playbook_dir_not_cwd(tmp_path):
    _write(tmp_path / "pb", {"pb.yml": """
- hosts: localhost
  gather_facts: false
  tasks:
    - include_role: name=r
""", "roles/r/tasks/main.yml": """
- debug: msg=FROM_ROLE
"""})
    other = tmp_path / "elsewhere"
    other.mkdir()
    playbook = tmp_path / "pb" / "pb.yml"
    expected = _ansible(playbook)
    assert expected[0] == ["FROM_ROLE"]
    assert _ansiroll(playbook, tmp_path, cwd=str(other)) == expected


def test_lookup_order_matches_ansible(tmp_path):
    dest = tmp_path / "dest.txt"
    _write(tmp_path, {"pb.yml": """
- hosts: localhost
  gather_facts: false
  tasks:
    - include_tasks: foo.yml
    - copy: src=cfg.txt dest=%s
    - debug: msg="{{ lookup('file', '%s') }}"
    - include_role: name=r
""" % (dest, dest), "foo.yml": "- debug: msg=TOP_LEVEL_FOO\n",
        "tasks/foo.yml": "- debug: msg=TASKS_DIR_FOO\n",
        "cfg.txt": "from-playbook-dir\n",
        "templates/cfg.txt": "from-templates-dir\n",
        "roles/r/tasks/main.yml": """
- template: src=t.txt dest=%s
- debug: msg="{{ lookup('file', '%s') }}"
""" % (dest, dest),
        "roles/r/files/t.txt": "role-files\n",
        "roles/r/templates/t.txt": "role-templates\n",
        "roles/r/t.txt": "role-root\n"})
    expected = _ansible(tmp_path / "pb.yml")
    dest.unlink()
    assert expected[0] == ["TOP_LEVEL_FOO", "from-playbook-dir", "role-templates"]
    assert _ansiroll(tmp_path / "pb.yml", tmp_path) == expected


def test_tree_shake_keeps_loop_shadowed_and_runtime_conditions(tmp_path):
    _write(tmp_path, {"pb.yml": """
- hosts: localhost
  gather_facts: false
  tasks:
    - debug: msg="LOOPVAR env={{ env }}"
      loop: [dev]
      loop_control: {loop_var: env}
      when: env == 'dev'
    - debug: msg="IDX"
      loop: [a]
      loop_control: {index_var: env}
      when: env == 0
    - debug: msg="TIME"
      when: now().year > 2000
    - debug: msg="RANDOM"
      when: "[true, true] | random"
    - debug: msg="SHAKEN"
      when: env == 'dev'
"""})
    expected = _ansible(tmp_path / "pb.yml", "-e", "env=prod")
    assert expected[0] == ["LOOPVAR env=dev", "IDX", "TIME", "RANDOM"]
    _source, manifest = compile_playbook(str(tmp_path / "pb.yml"),
                                         extra_vars={"env": "prod"}, tree_shake=True)
    assert manifest["tree_shake"]["removed_nodes"] == 1
    # Messages match; the recap differs only by the removed (skipped) task.
    got = _ansiroll(tmp_path / "pb.yml", tmp_path, "--tree-shake", "-e", "env=prod")
    assert got[0] == expected[0]


def test_tree_shake_keeps_enclosing_include_loop_bindings(tmp_path):
    _write(tmp_path, {"pb.yml": """
- hosts: localhost
  gather_facts: false
  tasks:
    - include_tasks: outer.yml
      loop: [dev]
      loop_control: {loop_var: env, index_var: position}
    - debug: msg=OUTSIDE
      when: env == 'dev'
""", "outer.yml": """
- block:
    - include_tasks: inner.yml
""", "inner.yml": """
- debug: msg=INHERITED_LOOP
  when:
    - env == 'dev'
    - position == 0
- debug: msg=LINEAR_EXTRA_VARS
  when: env == 'prod'
"""})
    playbook = tmp_path / "pb.yml"
    args = ("-e", "env=prod position=3")
    extra = {"env": "prod", "position": "3"}
    # Extra vars outrank the include parameters that carry the loop values, in linear and in ansiroll alike.
    expected = _ansible(playbook, *args)
    assert expected[0] == ["LINEAR_EXTRA_VARS"]
    assert _ansible(playbook, *args, strategy="ansiroll.core.ansiroll") == expected
    assert _ansiroll(playbook, tmp_path, *args) == expected
    source, manifest = compile_playbook(str(playbook), extra_vars=extra, tree_shake=True)
    assert manifest["tree_shake"]["removed_nodes"] == 1
    assert manifest["tree_shake"]["simplified_conditions"] == 0
    assert "OUTSIDE" not in json.dumps(_bundle_json(source))
    assert _ansiroll(playbook, tmp_path, "--tree-shake", *args)[0] == expected[0]


def test_tree_shake_keeps_recursive_include_loop_bindings(tmp_path):
    _write(tmp_path, {"pb.yml": """
- hosts: localhost
  gather_facts: false
  vars: {depth: 0}
  tasks:
    - include_tasks: recursive.yml
""", "recursive.yml": """
- debug: msg=RECURSIVE_LOOP
  when: env == 'dev'
- set_fact: {depth: "{{ depth | int + 1 }}"}
- include_tasks: recursive.yml
  loop: [dev]
  loop_control: {loop_var: env}
  when: depth | int < 2
"""})
    playbook = tmp_path / "pb.yml"
    args = ("-e", "env=prod")
    source, manifest = compile_playbook(
        str(playbook), extra_vars={"env": "prod"}, tree_shake=True,
    )
    nodes = _task_nodes(_bundle_json(source)[0]["tasks"])
    assert any(node.get("tasks_ref") for node in nodes)
    assert manifest["tree_shake"]["removed_nodes"] == 0
    # Extra vars outrank the include's loop_var, so the recursion never sees env == 'dev'.
    assert _ansible(playbook, *args)[0] == []
    assert _ansiroll(playbook, tmp_path, "--tree-shake", *args)[0] == []


def test_freeze_playbook_vars_follows_runtime_dependencies(tmp_path):
    _write(tmp_path, {"pb.yml": """
- hosts: localhost
  gather_facts: false
  vars:
    selected: initial
    intermediate: "{{ selected }}"
    rendered: "{{ intermediate }}"
    collection: ["{{ rendered }}"]
    scoped: outer
    scoped_alias: "{{ scoped }}"
    stable: constant
  tasks:
    - set_fact: {selected: updated}
    - debug:
        msg: "{{ collection[0] }} {{ stable }}"
    - debug: msg=SCOPED
      vars: {scoped: inner}
"""})
    playbook = tmp_path / "pb.yml"
    _source, manifest = compile_playbook(str(playbook), freeze_playbook_vars=True)
    info = manifest["tree_shake"]
    assert info["frozen_var_names"] == ["stable"]
    for name in ("intermediate", "rendered", "collection", "scoped_alias"):
        assert info["skipped_playbook_vars"][name] == "depends on a runtime variable"
        with pytest.raises(ValueError, match="depends on a runtime variable"):
            compile_playbook(str(playbook), freeze_vars=[name])
    expected = _ansible(playbook)
    assert expected[0] == ["updated constant", "SCOPED"]
    assert _ansible(playbook, strategy="ansiroll.core.ansiroll") == expected
    assert _ansiroll(playbook, tmp_path, "--freeze-playbook-vars") == expected


def test_frozen_vars_do_not_leak_or_conflict_across_plays(tmp_path):
    _write(tmp_path, {"pb.yml": """
- hosts: localhost
  gather_facts: false
  vars: {x: one, pkg: nginx, same: s}
  tasks: [{debug: {msg: "{{ x }} {{ pkg }} {{ same }}"}}]
- hosts: localhost
  gather_facts: false
  vars: {pkg: redis, same: s}
  tasks: [{debug: {msg: "{{ pkg }} {{ same }}"}}]
"""})
    _source, manifest = compile_playbook(str(tmp_path / "pb.yml"),
                                         freeze_playbook_vars=True)
    info = manifest["tree_shake"]
    assert info["frozen_var_names"] == ["same"]
    assert info["skipped_playbook_vars"] == {
        "pkg": "plays define different values",
        "x": "not defined in every play",
    }
    for name in ("x", "pkg"):
        with pytest.raises(ValueError):
            compile_playbook(str(tmp_path / "pb.yml"), freeze_vars=[name])
    assert _ansiroll(tmp_path / "pb.yml", tmp_path,
                     "--freeze-playbook-vars") == _ansible(tmp_path / "pb.yml")


def test_unsupported_module_inside_include_and_handler_is_marked(tmp_path):
    _write(tmp_path, {"pb.yml": """
- hosts: localhost
  gather_facts: false
  tasks:
    - include_tasks: inc.yml
  handlers:
    - name: h
      bad:
""", "inc.yml": "- bad:\n", "library/bad.py": "def main(:\n    pass\n"})
    _source, manifest = compile_playbook(str(tmp_path / "pb.yml"))
    assert [u["action"] for u in manifest["unsupported_modules"]] == ["bad"]
    assert len(manifest["fallback_tasks"]) == 2
    play = _bundle_json(_source)[0]
    bad = [n for n in _task_nodes(play["tasks"]) if n.get("action") == "bad"]
    assert len(bad) == 1 and bad[0]["fallback"] is True
    handlers = list(_task_nodes(play["handlers"]))
    assert len(handlers) == 1 and handlers[0]["fallback"] is True


def test_two_compiles_are_byte_identical(tmp_path):
    _write(tmp_path, {"pb.yml": """
- hosts: localhost
  gather_facts: false
  roles: [r]
  tasks:
    - copy: src=a.txt dest=/tmp/never
      when: false
    - include_role: name=r
""", "files/a.txt": "a\n", "roles/r/tasks/main.yml": """
- template: src="{{ item.name }}" dest=/tmp/never
  loop: "{{ things | default([]) }}"
""", "roles/r/templates/z/b.j2": "b\n", "roles/r/templates/a.j2": "a\n"})
    first = compile_playbook(str(tmp_path / "pb.yml"))[0]
    second = compile_playbook(str(tmp_path / "pb.yml"))[0]
    assert first == second
    nodes = list(_task_nodes(_bundle_json(first)[0]["tasks"]))
    copy_task = [n for n in nodes if n.get("action") == "copy"][0]
    assert copy_task["_baked"] and "_baked_meta" not in copy_task
    tree = [n for n in nodes if n.get("_baked_tree")][0]
    assert list(tree["_baked"]) == ["a.j2", "z/b.j2"]


def test_extra_vars_follow_ansible_parse_order(tmp_path):
    assert _load_extra_vars(["msg=hello: world"]) == {
        "msg": "hello:", "_raw_params": "world"}
    assert _load_extra_vars(['{"a": 1}', "b=2"]) == {"a": 1, "b": "2"}
    with pytest.raises(ValueError):
        _load_extra_vars(["./vars.yml"])
    with pytest.raises(ValueError):
        _load_extra_vars(["[1, 2]"])


def test_cli_reports_freeze_errors_cleanly(tmp_path, capsys):
    _write(tmp_path, {"pb.yml": """
- hosts: localhost
  gather_facts: false
  vars: {x: one}
  tasks: [{debug: {msg: "{{ x }}"}}]
- hosts: localhost
  gather_facts: false
  tasks: []
"""})
    rc = main(["compile", str(tmp_path / "pb.yml"), "-o", str(tmp_path / "o.py"),
               "--freeze-var", "x"])
    err = capsys.readouterr().err
    assert rc == 2
    assert "Traceback" not in err
    assert "ansiroll: cannot freeze 'x'" in err


def test_tree_shake_keeps_conditions_on_jinja_globals(tmp_path):
    _write(tmp_path, {"pb.yml": """
- hosts: localhost
  gather_facts: false
  tasks:
    - debug: msg=NEVER
      when: now().year == 1999
    - debug: msg=STAMP
      when: "'%Y' | strftime == '1999'"
"""})
    _source, manifest = compile_playbook(str(tmp_path / "pb.yml"), tree_shake=True)
    assert manifest["tree_shake"]["removed_nodes"] == 0


@pytest.mark.parametrize("source_option", [
    "remote_src=y", "copy=false", "copy='{{ archive_on_controller }}'",
    "copy=false remote_src='{{ omit }}'", "remote_src=y copy='{{ omit }}'",
])
def test_unarchive_remote_source_reads_target_at_runtime(tmp_path, source_option):
    archive = tmp_path / "a.tgz"
    out = tmp_path / "out"
    out.mkdir()
    _write(tmp_path, {"pb.yml": """
- hosts: localhost
  gather_facts: false
  vars: {archive_on_controller: false}
  tasks:
    - unarchive: src=%s dest=%s %s
    - debug: msg="{{ lookup('file', '%s/f.txt') }}"
""" % (archive, out, source_option, out)})
    compiled = tmp_path / "compiled.py"
    proc = subprocess.run(
        [sys.executable, "-m", "ansiroll.cli", "compile", str(tmp_path / "pb.yml"),
         "-o", str(compiled)], cwd=ROOT, env=_env(), capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr
    payload = tmp_path / "payload"
    payload.mkdir()
    (payload / "f.txt").write_text("ON_TARGET\n")
    subprocess.check_call(["tar", "czf", str(archive), "-C", str(payload), "f.txt"])
    run = subprocess.run([sys.executable, str(compiled)], env=_env(),
                         capture_output=True, text=True)
    assert run.returncode == 0, run.stdout + run.stderr
    got = _summary(run.stdout + run.stderr)
    (out / "f.txt").unlink()
    assert got == _ansible(tmp_path / "pb.yml")
    assert got[0] == ["ON_TARGET"]


@pytest.mark.parametrize("source_options", [
    "copy=false", "copy=false remote_src='{{ omit }}'", "remote_src=y copy='{{ omit }}'",
    "copy='{{ false }}'", "copy='{{ true }}' remote_src=false",
])
def test_unarchive_remote_source_does_not_bake_a_controller_file(tmp_path, source_options):
    _write(tmp_path, {"pb.yml": """
- hosts: localhost
  gather_facts: false
  tasks:
    - unarchive: src=archive.tgz dest=/tmp %s
""" % source_options, "archive.tgz": "controller-only contents"})
    _, manifest = compile_playbook(str(tmp_path / "pb.yml"))
    assert manifest["bundles"]["asset_count"] == 0


@pytest.mark.parametrize("source_options", [
    "copy=false remote_src=false",
    "copy=false remote_src=true",
    "copy=true remote_src=false",
])
def test_unarchive_source_options_are_mutually_exclusive_before_lookup(tmp_path, source_options):
    _write(tmp_path, {"pb.yml": """
- hosts: localhost
  gather_facts: false
  tasks:
    - unarchive: src=/nonexistent/option-conflict.tgz dest=/tmp %s
""" % source_options})
    source, manifest = compile_playbook(str(tmp_path / "pb.yml"))
    assert manifest["fallback_tasks"] == []
    artifact = tmp_path / "compiled.py"
    artifact.write_text(source)
    result = subprocess.run([sys.executable, str(artifact)], cwd=tmp_path, capture_output=True, text=True, timeout=30)
    assert result.returncode != 0
    assert "parameters are mutually exclusive" in result.stdout + result.stderr


@pytest.mark.parametrize("action,decrypt,inherited", [
    ("copy", True, False), ("copy", False, False), ("copy", False, True), ("copy", True, True),
    ("unarchive", True, False),
])
def test_selected_vault_source_honors_decrypt_option(tmp_path, action, decrypt, inherited):
    from stat import S_IMODE

    from ansible.parsing.vault import VaultLib, VaultSecret
    from ansiroll.loader import _core_version

    secret = VaultSecret(b"synthetic-test-password")
    vault = VaultLib([("default", secret)])
    (tmp_path / "vault-password").write_bytes(secret.bytes)
    payload = b"synthetic-selected-payload\x00\xff"
    if action == "unarchive":
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as archive:
            archive.writestr("content.txt", payload)
        source = buffer.getvalue()
        destination = tmp_path / "extracted"
        destination.mkdir()
        installed = destination / "content.txt"
    else:
        source = payload
        destination = installed = tmp_path / "copied"
    ciphertext = vault.encrypt(source, secret=secret)
    controller_source = tmp_path / "selected.vault"
    controller_source.write_bytes(ciphertext)
    controller_source.chmod(0o644)
    task_option = "" if inherited else "\n        decrypt: " + str(decrypt).lower()
    default_action = "copy" if _core_version() < (2, 12) else "ansible.builtin.copy"
    defaults = ("\n  module_defaults: {%s: {decrypt: %s, mode: preserve}}" % (default_action, str(decrypt).lower())
                if inherited else "")
    _write(tmp_path, {"pb.yml": """
- hosts: localhost
  gather_facts: false%s
  tasks:
    - %s:
        src: selected.vault
        dest: %s%s%s
""" % (defaults, action, destination, task_option,
           "\n        mode: preserve" if action == "copy" and not inherited else "")})
    compiled, manifest = compile_playbook(str(tmp_path / "pb.yml"),
                                          vault_password_file=str(tmp_path / "vault-password"))
    assert bool(manifest.get("contains_vault_plaintext")) is decrypt
    (tmp_path / "selected.vault").unlink()
    artifact = tmp_path / "artifact.py"
    artifact.write_text(compiled)
    result = subprocess.run([sys.executable, str(artifact)], cwd=tmp_path, capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stdout + result.stderr
    assert installed.read_bytes() == (payload if decrypt else ciphertext)
    if action == "copy":
        assert S_IMODE(installed.stat().st_mode) == (0o600 if decrypt else 0o644)


@pytest.mark.parametrize("source_kind", [
    "vault-with-seed", "vault-without-seed", "vault-block", "vault-literal-loop",
    "vault-custom-loop", "vault-loop-block", "vault-numeric-loop-block", "vault-complete-block", "vault-index-loop",
    "plaintext", "remote", "templated-remote",
])
def test_unarchive_strategy_selects_live_archive_with_vault_credentials(tmp_path, source_kind):
    from ansible.parsing.vault import VaultLib, VaultSecret
    from tests import ansible_playbook_command

    secret = VaultSecret(b"synthetic-test-password")
    password_file = tmp_path / "vault-password"
    password_file.write_bytes(secret.bytes)
    payload = b"runtime archive payload\x00"
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("content.txt", payload)
    data = buffer.getvalue()
    files = tmp_path / "files"
    files.mkdir()
    destination = tmp_path / "extracted"
    destination.mkdir()
    if source_kind == "vault-with-seed":
        (files / "seed.zip").write_bytes(data)
    remote = source_kind in ("remote", "templated-remote")
    vault_source = source_kind.startswith("vault-")
    live = files / ("live-0.zip" if source_kind == "vault-index-loop" else "live.zip")
    if not vault_source:
        live.write_bytes(data)
    ciphertext = VaultLib([("default", secret)]).encrypt(data, secret=secret)
    playbook = tmp_path / "pb.yml"
    write_archive = """    - copy:
        content: "{{ ciphertext }}"
        dest: "{{ playbook_dir }}/files/%s"
        decrypt: false
      no_log: true
""" % live.name
    selector = ("{% if source_name == 'live' %}live{% else %}seed{% endif %}" if source_kind == "vault-block"
                else "{{ source_name }}")
    source = "{{ playbook_dir }}/files/" + selector + ".zip"
    loop = ""
    if source_kind in ("vault-literal-loop", "vault-custom-loop"):
        source = "{{ archive_path }}" if source_kind == "vault-custom-loop" else "{{ item }}"
        loop = "\n      loop: " + json.dumps([str(live)])
        if source_kind == "vault-custom-loop":
            loop += "\n      loop_control: {loop_var: archive_path}"
    elif source_kind == "vault-loop-block":
        source = "{{ playbook_dir }}/files/{% if item == 'live' %}{{ item }}{% else %}seed{% endif %}.zip"
        loop = "\n      loop: [live]"
    elif source_kind == "vault-numeric-loop-block":
        source = "{% if item == 7 %}files/live.zip{% else %}files/seed.zip{% endif %}"
        loop = "\n      loop: [7]"
    elif source_kind == "vault-complete-block":
        source = "{% if source_name == 'live' %}files/live.zip{% else %}files/seed.zip{% endif %}"
    elif source_kind == "vault-index-loop":
        source = "files/live-{{ archive_index }}.zip"
        loop = "\n      loop: [selected]\n      loop_control: {index_var: archive_index}"
    remote_option = '"{{ use_remote }}"' if source_kind == "templated-remote" else str(remote).lower()
    playbook.write_text("""- hosts: localhost
  gather_facts: false
  tasks:
%s    - set_fact: {source_name: live, use_remote: %s}
    - unarchive:
        src: "%s"
        dest: "{{ playbook_dir }}/extracted"
        remote_src: %s%s
""" % (write_archive if vault_source else "", str(remote).lower(), source, remote_option, loop))
    cmd = ansible_playbook_command() + [
        "-i", "localhost,", "-c", "local", "--vault-password-file", str(password_file),
        "-e", json.dumps({"ciphertext": ciphertext.decode("ascii"), "ansible_python_interpreter": sys.executable}),
        str(playbook),
    ]
    installed = destination / "content.txt"
    env = {**_env(), "ANSIBLE_COLLECTIONS_PATH": os.path.join(ROOT, "collections")}
    for strategy in ("linear", "ansiroll.core.ansiroll"):
        if vault_source and live.exists():
            live.unlink()
        run = subprocess.run(cmd, cwd=tmp_path, env={**env, "ANSIBLE_STRATEGY": strategy,
                             "ANSIROLL_NATIVE_ONLY": "0" if vault_source else "1"},
                             capture_output=True, text=True, timeout=90)
        assert run.returncode == 0, run.stdout + run.stderr
        assert installed.read_bytes() == payload
        if vault_source:
            assert live.read_bytes() == ciphertext
        installed.unlink()


def test_vault_strategy_keeps_literal_source_controller_side(tmp_path):
    from ansible.parsing.vault import VaultLib, VaultSecret
    from tests import ansible_playbook_command

    secret = VaultSecret(b"synthetic-test-password")
    password = tmp_path / "vault-password"
    password.write_bytes(secret.bytes)
    vault = VaultLib([("default", secret)])
    payload = b"private-to-the-selected-host"
    (tmp_path / "selected.vault").write_bytes(vault.encrypt(payload, secret=secret))
    playbook = tmp_path / "pb.yml"
    playbook.write_text("""- hosts: all
  gather_facts: false
  tasks:
    - copy:
        src: selected.vault
        dest: "{{ playbook_dir }}/installed"
      when: inventory_hostname == 'selected'
      diff: false
      register: saved
    - assert:
        that: saved.diff is not defined or not saved.diff
      when: inventory_hostname == 'selected'
""")
    env = {**_env(), "ANSIBLE_STRATEGY": "ansiroll.core.ansiroll",
           "ANSIBLE_COLLECTIONS_PATH": os.path.join(ROOT, "collections")}
    cmd = ansible_playbook_command() + ["-i", "selected,other,", "-c", "local", "--diff",
                                        "-e", "ansible_python_interpreter=" + sys.executable,
                                        "--vault-password-file", str(password), str(playbook)]
    blocked = subprocess.run(cmd, cwd=tmp_path, env={**env, "ANSIROLL_NATIVE_ONLY": "1"},
                             capture_output=True, text=True, timeout=45)
    assert blocked.returncode != 0
    assert "Vault source" in blocked.stderr
    assert not (tmp_path / "installed").exists()

    run = subprocess.run(cmd, cwd=tmp_path, env=env, capture_output=True, text=True, timeout=45)
    assert run.returncode == 0, run.stdout + run.stderr
    assert (tmp_path / "installed").read_bytes() == payload
    assert payload.decode() not in run.stdout + run.stderr


@pytest.mark.parametrize("opts", ["templated-defaults", "legacy-alias", "templated-content"])
def test_vault_source_baking_respects_default_scope_and_content(tmp_path, opts):
    from ansible.parsing.vault import VaultLib, VaultSecret
    from ansiroll.loader import _core_version

    legacy = _core_version() < (2, 12)
    if opts == "legacy-alias" and not legacy:
        pytest.skip("legacy Core uses the authored action and redirect chain")
    secret = VaultSecret(b"synthetic-test-password")
    ciphertext = VaultLib([("default", secret)]).encrypt(b"synthetic content", secret=secret)
    password = tmp_path / "vault-password"
    password.write_bytes(secret.bytes)
    (tmp_path / "selected.vault").write_bytes(ciphertext)
    action = "copy" if legacy else "ansible.builtin.copy"
    defaults = {
        "templated-defaults": f'  module_defaults:\n    {action}: "{{{{ source_options }}}}"\n',
        "legacy-alias": "  module_defaults: {copy: {decrypt: false}, ansible.builtin.copy: {decrypt: true}}\n",
        "templated-content": "",
    }[opts]
    content = '\n        content: "{{ omit }}"' if opts == "templated-content" else ""
    _write(tmp_path, {"pb.yml": """- hosts: localhost
  gather_facts: false
  vars:
    source_options: {decrypt: false}
""" + defaults + """  tasks:
    - copy:
        src: selected.vault
        dest: "{{ playbook_dir }}/installed"
""" + content})
    compiled, manifest = compile_playbook(str(tmp_path / "pb.yml"), vault_password_file=str(password))
    assert not manifest.get("contains_vault_plaintext")
    (tmp_path / "selected.vault").unlink()
    artifact = tmp_path / "artifact.py"
    artifact.write_text(compiled)
    result = subprocess.run([sys.executable, str(artifact)], cwd=tmp_path, capture_output=True, text=True, timeout=30)
    if opts == "templated-content":
        assert result.returncode != 0
        assert "content" in (result.stdout + result.stderr).split("Vault source requires controller decryption.", 1)[1]
        assert not (tmp_path / "installed").exists()
    else:
        assert result.returncode == 0, result.stdout + result.stderr
        assert (tmp_path / "installed").read_bytes() == ciphertext


@pytest.mark.parametrize("args_layer", ["free-form", "args", "remote-default"])
def test_copy_keeps_default_vault_encrypted_with_uncertain_source_options(tmp_path, args_layer):
    from ansible.parsing.vault import VaultLib, VaultSecret
    from ansiroll.loader import _core_version

    secret = VaultSecret(b"synthetic-test-password")
    password = tmp_path / "vault-password"
    password.write_bytes(secret.bytes)
    ciphertext = VaultLib([("default", secret)]).encrypt(b"unselected secret", secret=secret)
    (tmp_path / "selected.vault").write_bytes(ciphertext)
    target = tmp_path / "target-source"
    target.write_bytes(b"selected target data")
    default_action = "copy" if _core_version() < (2, 12) else "ansible.builtin.copy"
    options = '{"remote_src": true, "decrypt": false}' if args_layer == "remote-default" else '{"decrypt": false}'
    defaults = ('"{{ source_options }}"' if args_layer == "remote-default"
                else "{src: selected.vault}")
    actions = {
        "free-form": 'copy: "{{ copy_args }}"',
        "args": 'copy: {}\n      args: "{{ copy_args }}"',
        "remote-default": 'copy: {src: "{{ playbook_dir }}/target-source", dest: "{{ playbook_dir }}/installed"}',
    }
    _write(tmp_path, {"pb.yml": """- hosts: localhost
  gather_facts: false
  vars:
    copy_args: {dest: "{{ playbook_dir }}/installed", decrypt: false}
    source_options: OPTIONS
  module_defaults:
    DEFAULT_ACTION: DEFAULTS
  tasks:
    - ACTION
""".replace("OPTIONS", options).replace("DEFAULT_ACTION", default_action)
                 .replace("DEFAULTS", defaults).replace("- ACTION", "- " + actions[args_layer])})
    compiled, manifest = compile_playbook(str(tmp_path / "pb.yml"), vault_password_file=str(password))
    assert not manifest.get("contains_vault_plaintext")
    (tmp_path / "selected.vault").unlink()
    artifact = tmp_path / "artifact.py"
    artifact.write_text(compiled)
    result = subprocess.run([sys.executable, str(artifact)], cwd=tmp_path, capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stdout + result.stderr
    expected = target.read_bytes() if args_layer == "remote-default" else ciphertext
    assert (tmp_path / "installed").read_bytes() == expected


@pytest.mark.parametrize("options, defaults", [
    ("{remote_src: false, decrypt: false}", "{remote_src: true}"),
    ("{mode: preserve, decrypt: false}", "{}"),
])
def test_templated_copy_args_keep_encrypted_source_candidates(tmp_path, options, defaults):
    from stat import S_IMODE

    from ansible.parsing.vault import VaultLib, VaultSecret
    from ansiroll.loader import _core_version

    secret = VaultSecret(b"synthetic-test-password")
    password = tmp_path / "vault-password"
    password.write_bytes(secret.bytes)
    ciphertext = VaultLib([("default", secret)]).encrypt(b"synthetic vault payload", secret=secret)
    source = tmp_path / "selected.vault"
    source.write_bytes(ciphertext)
    source.chmod(0o640)
    action = "copy" if _core_version() < (2, 12) else "ansible.builtin.copy"
    playbook = tmp_path / "pb.yml"
    playbook.write_text(f"""- hosts: localhost
  gather_facts: false
  vars:
    options: {options}
  module_defaults:
    {action}: {defaults}
  tasks:
    - copy:
        src: selected.vault
        dest: "{{{{ playbook_dir }}}}/installed"
      args: "{{{{ options }}}}"
""")
    compiled, manifest = compile_playbook(str(playbook), vault_password_file=str(password))
    assert not manifest.get("contains_vault_plaintext")
    source.unlink()
    artifact = tmp_path / "artifact.py"
    artifact.write_text(compiled)
    result = subprocess.run([sys.executable, str(artifact)], cwd=tmp_path, capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stdout + result.stderr
    installed = tmp_path / "installed"
    assert installed.read_bytes() == ciphertext
    if "preserve" in options:
        assert S_IMODE(installed.stat().st_mode) == 0o640


def test_copy_combines_templated_action_and_args_layers(tmp_path):
    from stat import S_IMODE

    from ansiroll.loader import _core_version

    if _core_version() < (2, 19):
        pytest.skip("action argument mapping finalization uses modern Core semantics")
    playbook = tmp_path / "pb.yml"
    playbook.write_text("""- hosts: localhost
  gather_facts: false
  vars:
    options: {dest: "{{ playbook_dir }}/selected", content: chosen}
    defaults: {dest: "{{ playbook_dir }}/incorrect", content: shadowed, mode: '0640'}
  tasks:
    - copy: "{{ options }}"
      args: "{{ defaults }}"
""")
    _ansible(playbook, returncode=0)
    selected = tmp_path / "selected"
    assert selected.read_text() == "chosen"
    assert S_IMODE(selected.stat().st_mode) == 0o640
    selected.unlink()
    _ansiroll(playbook, tmp_path, returncode=0)
    assert selected.read_text() == "chosen"
    assert S_IMODE(selected.stat().st_mode) == 0o640
    assert not (tmp_path / "incorrect").exists()


def test_cli_protects_vault_artifacts_with_disabled_handlers(tmp_path):
    from stat import S_IMODE

    from ansible.parsing.vault import VaultLib, VaultSecret

    secret = VaultSecret(b"synthetic-test-password")
    password = tmp_path / "vault-password"
    password.write_bytes(secret.bytes)
    (tmp_path / "selected.vault").write_bytes(VaultLib([("default", secret)]).encrypt(b"private source", secret=secret))
    _write(tmp_path, {"pb.yml": """- hosts: localhost
  gather_facts: false
  tasks:
    - debug: {msg: present}
  handlers:
    - name: Disabled handler
      when: false
      copy: {src: selected.vault, dest: /unused}
"""})
    output, manifest = tmp_path / "compiled.py", tmp_path / "manifest.json"
    run = subprocess.run([sys.executable, "-m", "ansiroll.cli", "compile", str(tmp_path / "pb.yml"),
                          "--tree-shake", "--vault-password-file", str(password),
                          "-o", str(output), "-m", str(manifest)], cwd=ROOT, env=_env(),
                         capture_output=True, text=True, timeout=45)
    assert run.returncode == 0, run.stdout + run.stderr
    assert json.loads(manifest.read_text())["contains_vault_plaintext"]
    assert S_IMODE(output.stat().st_mode) == 0o700


@pytest.mark.skipif(os.geteuid() == 0, reason="root can open read-only files for writing")
def test_cli_keeps_existing_read_only_vault_output(tmp_path):
    from ansiroll.cli import _write_compile_files

    output = tmp_path / "compiled.py"
    output.write_text("existing artifact")
    output.chmod(0o444)
    previous = output.stat()
    with pytest.raises(PermissionError):
        _write_compile_files(str(output), None, "new private source", {"contains_vault_plaintext": True},
                             lambda *args: None)
    assert output.read_text() == "existing artifact"
    assert os.path.samestat(output.stat(), previous)


@pytest.mark.parametrize("path_form", ["direct", "symlink-parent", "symlink-leaf"])
def test_cli_replaces_public_vault_artifact_with_private_inode(tmp_path, path_form):
    from stat import S_IMODE

    from ansible.parsing.vault import VaultLib, VaultSecret

    secret = VaultSecret(b"synthetic-test-password")
    password = tmp_path / "vault-password"
    password.write_bytes(secret.bytes)
    config = tmp_path / "ansible.cfg"
    config.write_text("[defaults]\nvault_password_file = %s\n" % password)
    (tmp_path / "selected.vault").write_bytes(
        VaultLib([("default", secret)]).encrypt(b"private-source", secret=secret))
    playbook = tmp_path / "pb.yml"
    playbook.write_text("""- hosts: localhost
  gather_facts: false
  tasks:
    - copy: {src: selected.vault, dest: /unused}
""")
    artifact = output_path = tmp_path / "artifact.py"
    unrelated = None
    if path_form == "symlink-parent":
        inner = tmp_path / "vault-dir" / "inner"
        inner.mkdir(parents=True)
        link = tmp_path / "link"
        link.symlink_to(inner, target_is_directory=True)
        output_path = link / ".." / "artifact.py"
        artifact = inner.parent / "artifact.py"
        unrelated = tmp_path / "artifact.py"
        unrelated.write_text("unrelated file")
    elif path_form == "symlink-leaf":
        output_path = tmp_path / "link.py"
        output_path.symlink_to(artifact.name)
    artifact.write_text("previous public artifact")
    artifact.chmod(0o644)
    with artifact.open() as previous:
        result = subprocess.run(
            [sys.executable, "-m", "ansiroll.cli", "compile", str(playbook), "-o", str(output_path)],
            cwd=ROOT, env={**_env(), "ANSIBLE_CONFIG": str(config)},
            capture_output=True, text=True, timeout=45)
        assert result.returncode == 0, result.stdout + result.stderr
        assert previous.read() == "previous public artifact"
    assert S_IMODE(artifact.stat().st_mode) == 0o700

    assert output_path.samefile(artifact)
    if path_form == "symlink-leaf":
        assert output_path.is_symlink()
    if unrelated is not None:
        assert unrelated.read_text() == "unrelated file"


def test_vault_candidates_stay_encrypted_until_the_controller_selects_one(tmp_path):
    from ansible.parsing.vault import VaultLib, VaultSecret
    from tests import ansible_playbook_command

    secret = VaultSecret(b"synthetic-test-password")
    vault = VaultLib([("default", secret)])
    password_file = tmp_path / "vault-password"
    password_file.write_bytes(secret.bytes)
    payload = b"synthetic-unchosen-payload"
    ciphertext = vault.encrypt(payload, secret=secret)
    role = tmp_path / "roles" / "vault_sample"
    source_dir = role / "files"
    source_dir.mkdir(parents=True)
    (role / "tasks").mkdir()
    (source_dir / "profile-public.txt").write_bytes(b"public")
    (source_dir / "profile-private.txt").write_bytes(ciphertext)
    installed = tmp_path / "installed"
    playbook = tmp_path / "pb.yml"
    playbook.write_text("""
- hosts: localhost
  gather_facts: false
  vars:
    profile: public
  roles: [vault_sample]
""")
    (role / "tasks" / "main.yml").write_text("""
- copy:
    src: "profile-{{ profile }}.txt"
    dest: %s
    decrypt: "{{ decrypt_source | default(true) }}"
""" % installed)

    source, _ = compile_playbook(str(playbook), vault_password_file=str(password_file))
    data = re.search(r"_ANSIROLL_DATA_BUNDLE = b'([^']*)'", source).group(1)
    with zipfile.ZipFile(io.BytesIO(base64.b64decode(data))) as bundle:
        assets = [bundle.read(name) for name in bundle.namelist() if name.startswith("assets/")]
    assert ciphertext in assets
    assert all(payload not in asset for asset in assets)
    artifact = tmp_path / "artifact.py"
    artifact.write_text(source)

    def run(extra):
        return subprocess.run(
            [sys.executable, str(artifact)], cwd=tmp_path,
            env={**os.environ, "ANSIROLL_EXTRA_VARS": json.dumps(extra)},
            capture_output=True, text=True, timeout=30,
        )

    public = run({})
    assert public.returncode == 0, public.stdout + public.stderr
    assert installed.read_bytes() == b"public"
    private = run({"profile": "private"})
    assert private.returncode != 0
    assert "Vault source requires controller decryption" in private.stdout + private.stderr
    encrypted = run({"profile": "private", "decrypt_source": False})
    assert encrypted.returncode == 0, encrypted.stdout + encrypted.stderr
    assert installed.read_bytes() == ciphertext

    strategy = subprocess.run(
        ansible_playbook_command() + ["-i", "localhost,", "-c", "local",
                                     "-e", "ansible_python_interpreter=" + sys.executable,
                                     "--vault-password-file", str(password_file), "-e", "profile=private", str(playbook)],
        cwd=tmp_path, env={**_env(), "ANSIBLE_STRATEGY": "ansiroll.core.ansiroll",
                           "ANSIBLE_COLLECTIONS_PATH": os.path.join(ROOT, "collections")},
        capture_output=True, text=True, timeout=60,
    )
    assert strategy.returncode == 0, strategy.stdout + strategy.stderr
    assert installed.read_bytes() == payload


def test_copy_rejects_a_runtime_fetched_vault_source_before_writing(tmp_path):
    from ansible.parsing.vault import VaultLib, VaultSecret
    from ansiroll.runtime import Runtime

    secret = VaultSecret(b"synthetic-test-password")
    encrypted = VaultLib([("default", secret)]).encrypt(b"controller-only-text", secret=secret)
    dest = tmp_path / "installed"
    runtime = Runtime({}, "", {})
    runtime.controller_source_fn = lambda source: {"data": encrypted}
    result = runtime._run_file_action("copy", {}, {"src": "runtime.vault", "dest": str(dest)}, {})
    assert result["failed"]
    assert "Vault source requires controller decryption" in result["msg"]
    assert not dest.exists()


@pytest.mark.parametrize("decrypt", [False, True])
@pytest.mark.parametrize("absolute", [False, True], ids=["role-relative", "absolute"])
def test_strategy_copies_vault_source_created_during_play(tmp_path, decrypt, absolute):
    from stat import S_IMODE

    from ansible.parsing.vault import VaultLib, VaultSecret

    secret = VaultSecret(b"synthetic-test-password")
    password = tmp_path / "vault-password"
    password.write_bytes(secret.bytes)
    payload = b"selected synthetic vault data\n"
    encrypted = VaultLib([("default", secret)]).encrypt(payload, secret=secret)
    _write(tmp_path, {
        "pb.yml": "- hosts: localhost\n  gather_facts: false\n  roles: [payload]\n",
        "roles/payload/files/seed.vault": "plaintext candidate\n",
        "roles/payload/tasks/main.yml": """- copy:
    content: '{{ encrypted_fixture }}'
    dest: '{{ role_path }}/files/runtime.vault'
    decrypt: false
    mode: '0640'
- set_fact:
    source_name: runtime
- copy:
    src: 'SOURCE'
    dest: '{{ playbook_dir }}/installed'
    decrypt: DECRYPT
    mode: preserve
  diff: false
""".replace("DECRYPT", json.dumps(decrypt))
                   .replace("SOURCE", ("{{ playbook_dir }}/roles/payload/files/" if absolute else "")
                            + "{{ source_name }}.vault"),
    })
    from tests import ansible_playbook_command

    cmd = ansible_playbook_command() + ["-i", "localhost,", "-c", "local", "--vault-password-file", str(password),
                                        "-e", json.dumps({"encrypted_fixture": encrypted.decode()}),
                                        "-e", "ansible_python_interpreter=" + sys.executable, str(tmp_path / "pb.yml")]
    env = {**_env(), "ANSIBLE_STRATEGY": "ansiroll.core.ansiroll", "ANSIROLL_PROVENANCE": "1"}
    if not decrypt:
        env["ANSIROLL_NATIVE_ONLY"] = "1"
    result = subprocess.run(cmd, cwd=tmp_path, env=env, capture_output=True, text=True, timeout=45)
    assert result.returncode == 0, result.stdout + result.stderr
    records = [json.loads(line.split("ANSIROLL_PROVENANCE ", 1)[1])
               for line in result.stdout.splitlines() if "ANSIROLL_PROVENANCE " in line]
    assert any(record["scope"] == "play" and record["mode"] == ("linear-fallback" if decrypt else "native-agent")
               for record in records)
    installed = tmp_path / "installed"
    assert (tmp_path / "roles/payload/files/runtime.vault").read_bytes() == encrypted
    assert installed.read_bytes() == (payload if decrypt else encrypted)
    assert S_IMODE(installed.stat().st_mode) == (0o600 if decrypt else 0o640)


def test_builtin_unarchive_normalizes_options_before_dispatch():
    from ansiroll.runtime import Runtime

    rt = Runtime({}, "", {})
    calls = []

    def invoke(task, args, become, ctx):
        calls.append(args)
        return {"changed": False}

    rt.delegate_fn = invoke
    common = {"delegate_to": "localhost", "action": "ansible.builtin.unarchive"}
    rt._exec_one(dict(common, args={"copy": False, "src": "https://example.invalid/archive", "decrypt": False}), {})
    assert calls == [{"src": "https://example.invalid/archive", "remote_src": True, "decrypt": False}]
    result = rt._exec_one(dict(common, args={"copy": True, "remote_src": False, "src": "archive"}), {})
    assert result["failed"]
    assert "mutually exclusive" in result["msg"]
    assert len(calls) == 1
    rt._exec_one(dict(common, action="vendor.tools.unarchive",
                     args={"copy": "custom", "remote_src": True}), {})
    assert calls[-1] == {"copy": "custom", "remote_src": True}


def test_unarchive_binary_copy_flag_is_baked_as_controller_source(tmp_path):
    _write(tmp_path, {"pb.yml": """- hosts: localhost
  gather_facts: false
  tasks:
    - unarchive: {src: archive.tgz, dest: /tmp, copy: !!binary WUVT}
""", "archive.tgz": "controller-only contents"})
    _, manifest = compile_playbook(str(tmp_path / "pb.yml"))
    assert manifest["bundles"]["asset_count"] == 1


def test_unarchive_keeps_controller_candidates_in_mixed_source_loop(tmp_path):
    _write(tmp_path, {"pb.yml": """- hosts: localhost
  gather_facts: false
  tasks:
    - unarchive:
        src: "{{ item }}"
        dest: /tmp
        copy: "{{ item == 'controller.tgz' }}"
      loop: [controller.tgz, target.tgz]
""", "controller.tgz": "controller-only contents"})
    _, manifest = compile_playbook(str(tmp_path / "pb.yml"))
    assert manifest["bundles"]["asset_count"] == 1


def test_copy_content_wins_over_remote_src(tmp_path):
    dest = tmp_path / "dest.txt"
    _write(tmp_path, {"pb.yml": """
- hosts: localhost
  gather_facts: false
  tasks:
    - copy: content=INLINE dest=%s remote_src=yes
    - debug: msg="{{ lookup('file', '%s') }}"
""" % (dest, dest)})
    expected = _ansible(tmp_path / "pb.yml")
    dest.unlink()
    assert expected[0] == ["INLINE"]
    assert _ansiroll(tmp_path / "pb.yml", tmp_path) == expected


def test_included_file_lookups_do_not_depend_on_cwd(tmp_path):
    dest = tmp_path / "pb" / "dest.txt"
    _write(tmp_path / "pb", {"pb.yml": """
- hosts: localhost
  gather_facts: false
  tasks:
    - import_tasks: inc/t.yml
    - include_tasks: inc/t.yml
""", "inc/t.yml": """
- debug: msg="{{ lookup('file', 'data.txt') }}"
- copy: src=data.txt dest=%s
- debug: msg="{{ lookup('file', '%s') }}"
""" % (dest, dest), "inc/files/data.txt": "INC_FILES\n",
        "files/data.txt": "PB_FILES\n"})
    _write(tmp_path / "decoy", {"files/data.txt": "DECOY\n", "data.txt": "DECOY\n"})
    playbook = tmp_path / "pb" / "pb.yml"
    expected = _ansible(playbook)
    dest.unlink()
    assert expected[0] == ["INC_FILES"] * 4
    assert _ansiroll(playbook, tmp_path, cwd=str(tmp_path / "decoy")) == expected


def test_register_and_loop_vars_are_not_frozen(tmp_path):
    _write(tmp_path, {"pb.yml": """
- hosts: localhost
  gather_facts: false
  vars: {res: play, it: play, idx: play}
  tasks:
    - command: echo hi
      register: res
    - include_tasks: inc.yml
      loop: [a]
      loop_control: {loop_var: it, index_var: idx}
""", "inc.yml": '- debug: msg="{{ res.stdout }} {{ it }} {{ idx }}"\n'})
    _source, manifest = compile_playbook(str(tmp_path / "pb.yml"),
                                         freeze_playbook_vars=True)
    assert manifest["tree_shake"]["frozen_var_names"] == []
    assert sorted(manifest["tree_shake"]["skipped_playbook_vars"]) == ["idx", "it", "res"]
    for name in ("res", "it", "idx"):
        with pytest.raises(ValueError):
            compile_playbook(str(tmp_path / "pb.yml"), freeze_vars=[name])
    expected = _ansible(tmp_path / "pb.yml")
    assert expected[0] == ["hi a 0"]
    assert _ansiroll(tmp_path / "pb.yml", tmp_path, "--freeze-playbook-vars") == expected


def test_time_and_host_dependent_values_are_not_frozen_or_shaken(tmp_path, monkeypatch):
    compile_home = tmp_path / "compile-home"
    runtime_home = tmp_path / "runtime-home"
    link = tmp_path / "link"
    link.symlink_to(tmp_path / "compile-target")
    monkeypatch.setenv("HOME", str(compile_home))
    _write(tmp_path, {"pb.yml": """
- hosts: localhost
  gather_facts: false
  vars:
    stamp: "{{ now().year }}"
    home: "{{ '~' | expanduser }}"
    target: "{{ '%s' | realpath }}"
    alias: "{{ stamp }}"
    fixed: "{{ 'a' | upper }}"
  tasks:
    - debug: msg="{{ stamp }} {{ home }} {{ target }} {{ alias }} {{ fixed }}"
    - debug: msg=HOME
      when: "'~' | expanduser == '%s'"
    - debug: msg=LINK
      when: "'%s' | realpath == '%s'"
""" % (link, compile_home, link, tmp_path / "runtime-target")})
    playbook = tmp_path / "pb.yml"
    source, manifest = compile_playbook(str(playbook),
                                        freeze_playbook_vars=True, tree_shake=True)
    info = manifest["tree_shake"]
    assert info["frozen_var_names"] == ["fixed"]
    assert sorted(info["skipped_playbook_vars"]) == ["alias", "home", "stamp", "target"]
    assert info["removed_nodes"] == 0
    assert info["simplified_conditions"] == 0

    compiled = tmp_path / "compiled.py"
    compiled.write_text(source)
    link.unlink()
    link.symlink_to(tmp_path / "runtime-target")
    monkeypatch.setenv("HOME", str(runtime_home))
    run = subprocess.run([sys.executable, str(compiled)], cwd=tmp_path, env=_env(),
                         capture_output=True, text=True, check=True)
    expected = _ansible(playbook)
    year = datetime.now().year
    assert expected[0] == ["%s %s %s %s A" % (year, runtime_home, link.resolve(), year),
                           "LINK"]
    assert _summary(run.stdout) == expected


def test_explicit_freeze_allows_deterministic_jinja_globals(tmp_path):
    _write(tmp_path, {"pb.yml": """
- hosts: localhost
  gather_facts: false
  vars:
    ports: "{{ range(8000, 8003) | list }}"
  tasks:
    - debug: msg="{{ ports | join(',') }}"
"""})
    playbook = tmp_path / "pb.yml"
    source, manifest = compile_playbook(str(playbook), freeze_vars=["ports"])
    assert manifest["tree_shake"]["frozen_var_names"] == ["ports"]
    assert _bundle_json(source, "frozen_vars.json")["ports"] == [8000, 8001, 8002]
    expected = _ansible(playbook)
    assert expected[0] == ["8000,8001,8002"]
    assert _ansiroll(playbook, tmp_path, "--freeze-var", "ports") == expected


def test_runtime_filters_passed_to_map_stay_dynamic(tmp_path, monkeypatch):
    compile_home = tmp_path / "compile-home"
    runtime_home = tmp_path / "runtime-home"
    monkeypatch.setenv("HOME", str(compile_home))
    _write(tmp_path, {"pb.yml": """
- hosts: localhost
  gather_facts: false
  vars:
    filter_name: expanduser
    home: "{{ ['~'] | map('expanduser') | first }}"
    indirect_home: "{{ ['~'] | map(filter_name) | first }}"
    fixed: "{{ ['a'] | map('upper') | first }}"
  tasks:
    - debug: msg="{{ home }} {{ indirect_home }} {{ fixed }}"
    - debug: msg=RUNTIME
      when: "(['~'] | map('expanduser') | first) == '%s'"
""" % runtime_home})
    playbook = tmp_path / "pb.yml"
    source, manifest = compile_playbook(str(playbook), freeze_playbook_vars=True,
                                        tree_shake=True)
    info = manifest["tree_shake"]
    assert info["frozen_var_names"] == ["filter_name", "fixed"]
    assert sorted(info["skipped_playbook_vars"]) == ["home", "indirect_home"]
    assert info["removed_nodes"] == 0
    with pytest.raises(ValueError, match="'home' is unresolved"):
        compile_playbook(str(playbook), freeze_vars=["home"])

    compiled = tmp_path / "compiled.py"
    compiled.write_text(source)
    monkeypatch.setenv("HOME", str(runtime_home))
    run = subprocess.run([sys.executable, str(compiled)], cwd=tmp_path, env=_env(),
                         capture_output=True, text=True, check=True)
    expected = _ansible(playbook)
    assert expected[0] == ["%s %s A" % (runtime_home, runtime_home), "RUNTIME"]
    assert _summary(run.stdout) == expected


def test_include_tasks_under_include_role_resolves_like_ansible(tmp_path):
    _write(tmp_path, {"pb.yml": """
- hosts: localhost
  gather_facts: false
  tasks:
    - include_role: name=r
""", "roles/r/tasks/main.yml": "- include_tasks: sub/a.yml\n",
        "roles/r/tasks/sub/a.yml": "- include_tasks: x.yml\n",
        "roles/r/sub/x.yml": "- debug: msg=ROLE_SUB_X\n"})
    expected = _ansible(tmp_path / "pb.yml")
    assert expected[0] == ["ROLE_SUB_X"]
    assert _ansiroll(tmp_path / "pb.yml", tmp_path) == expected


def test_nested_include_filename_uses_role_invocation_vars(tmp_path):
    _write(tmp_path, {"pb.yml": """
- hosts: localhost
  gather_facts: false
  vars: {selection: leaf}
  tasks:
    - include_role: name=r
      vars: {part: "{{ selection }}"}
""", "roles/r/tasks/main.yml": "- include_tasks: sub/entry.yml\n",
        "roles/r/tasks/sub/entry.yml": '- include_tasks: "{{ part }}.yml"\n',
        "roles/r/tasks/sub/leaf.yml": "- debug: msg=SCOPED\n",
        "roles/r/tasks/sub/extra.yml": "- debug: msg=EXTRA\n",
        "roles/r/defaults/main.yml": "part: decoy\n"})
    playbook = tmp_path / "pb.yml"
    expected = _ansible(playbook)
    assert expected[0] == ["SCOPED"]
    assert _ansiroll(playbook, tmp_path) == expected
    args = ("-e", "part=extra")
    expected = _ansible(playbook, *args)
    assert expected[0] == ["EXTRA"]
    assert _ansiroll(playbook, tmp_path, *args) == expected
    assert _ansible(playbook, *args, strategy="ansiroll.core.ansiroll") == expected


@pytest.mark.parametrize("writer, filename", [
    ("set_fact: {selected: second.yml}", "{{ selected }}"),
    ("set_fact: {selected: second.yml}", "{{ lookup('vars', 'selected') }}"),
    ("set_fact: {selected: second.yml}", "{{ query('ansible.builtin.vars', 'selected')[0] }}"),
    ("set_fact: {selected: second.yml}", "{{ q('ansible.legacy.vars', 'selected')[0] }}"),
    ("command: printf second.yml\n  register: selected", "{{ alias }}"),
])
def test_runtime_include_filename_is_left_as_fallback(tmp_path, writer, filename):
    _write(tmp_path, {"pb.yml": """
- hosts: localhost
  gather_facts: false
  vars:
    selected: first.yml
    intermediate: "{{ selected.stdout | default(selected) }}"
    alias: "{{ intermediate }}"
  tasks:
    - include_tasks: writer.yml
    - name: Select task file
      include_tasks: "%s"
""" % filename,
        "writer.yml": "- " + writer + "\n",
        "first.yml": "- debug: msg=STALE\n",
        "second.yml": "- debug: msg=RUNTIME\n",
        "extra.yml": "- debug: msg=EXTRA\n"})
    playbook = tmp_path / "pb.yml"
    assert _ansible(playbook)[0] == ["RUNTIME"]
    source, manifest = compile_playbook(str(playbook))
    assert [item["name"] for item in manifest["fallback_tasks"]] == ["Select task file"]
    assert "STALE" not in json.dumps(_bundle_json(source))
    # Dynamic include_tasks currently fail through the controller path. The
    # compiled artifact must fail too, with neither execution choosing STALE.
    strategy = _ansible(playbook, strategy="ansiroll.core.ansiroll", returncode=2)
    standalone = _ansiroll(playbook, tmp_path, returncode=1)
    assert "STALE" not in strategy[0] + standalone[0]
    assert strategy[1][3] == standalone[1][3] == 1

    args = ("-e", "selected=extra.yml")
    expected = _ansible(playbook, *args)
    assert expected[0] == ["EXTRA"]
    from ansible.release import __version__

    if __version__.startswith("2.10.") and "ansible.builtin.vars" in filename:
        # The 2.10 standalone Templar cannot load this qualified lookup.
        return
    assert compile_playbook(str(playbook), extra_vars={"selected": "extra.yml"})[1][
        "fallback_tasks"] == []
    assert _ansible(playbook, *args, strategy="ansiroll.core.ansiroll") == expected
    assert _ansiroll(playbook, tmp_path, *args) == expected


@pytest.mark.parametrize("lookup", ["lookup('vars', selector)", "lookup(plugin, 'selected')"])
def test_dynamic_vars_lookup_include_filename_is_left_as_fallback(tmp_path, lookup):
    _write(tmp_path, {"pb.yml": """
- hosts: localhost
  gather_facts: false
  vars:
    selector: selected
    plugin: vars
    selected: first.yml
  tasks:
    - set_fact: {selected: second.yml}
    - name: Select task file
      include_tasks: "{{ %s }}"
""" % lookup, "first.yml": "- debug: msg=STALE\n", "second.yml": "- debug: msg=RUNTIME\n"})
    playbook = tmp_path / "pb.yml"
    assert _ansible(playbook)[0] == ["RUNTIME"]
    source, manifest = compile_playbook(str(playbook))
    assert [item["name"] for item in manifest["fallback_tasks"]] == ["Select task file"]
    assert "STALE" not in json.dumps(_bundle_json(source))


@pytest.mark.parametrize("entry", ["config.yml", "[absent.yml, config.yml]"])
def test_include_filename_uses_vars_files_before_play_vars(tmp_path, entry):
    from ansible.release import __version__

    major_minor = tuple(int(part) for part in __version__.split(".")[:2])
    # Ansible started searching the vars/ subdirectory in 2.12.
    config = "vars/config.yml" if major_minor >= (2, 12) else "config.yml"
    _write(tmp_path, {"pb.yml": """
- hosts: localhost
  gather_facts: false
  vars:
    selected: first.yml
    alias: "{{ selected }}"
  vars_files:
    - %s
  tasks:
    - include_tasks: "{{ alias }}"
""" % entry,
        config: "selected: second.yml\n",
        "first.yml": "- debug: msg=PLAY\n",
        "second.yml": "- debug: msg=VARS_FILE\n",
        "extra.yml": "- debug: msg=EXTRA\n"})
    playbook = tmp_path / "pb.yml"
    for args, marker in [((), "VARS_FILE"), (("-e", "selected=extra.yml"), "EXTRA")]:
        expected = _ansible(playbook, *args)
        assert expected[0] == [marker]
        assert _ansible(playbook, *args, strategy="ansiroll.core.ansiroll") == expected
        assert _ansiroll(playbook, tmp_path, *args) == expected


def test_include_filename_is_rechecked_after_discovering_nested_writes(tmp_path):
    _write(tmp_path, {"pb.yml": """
- hosts: localhost
  gather_facts: false
  vars:
    selected: first.yml
  tasks:
    - name: Select task file
      include_tasks: "{{ selected }}"
      when: false
    - include_tasks: writer.yml
""", "first.yml": "- debug: msg=STALE\n",
        "writer.yml": "- set_fact: {selected: second.yml}\n"})
    source, manifest = compile_playbook(str(tmp_path / "pb.yml"))
    assert [item["name"] for item in manifest["fallback_tasks"]] == ["Select task file"]
    assert "STALE" not in json.dumps(_bundle_json(source))


def test_nested_include_filename_merges_extra_vars(tmp_path, monkeypatch):
    from ansible import constants as C

    monkeypatch.setattr(C, "DEFAULT_HASH_BEHAVIOUR", "merge")
    monkeypatch.setenv("ANSIBLE_HASH_BEHAVIOUR", "merge")
    _write(tmp_path, {"pb.yml": """
- hosts: localhost
  gather_facts: false
  tasks:
    - include_role: name=r
      vars: {selection: {part: left}}
""", "roles/r/tasks/main.yml": "- include_tasks: sub/entry.yml\n",
        "roles/r/tasks/sub/entry.yml": '- include_tasks: "{{ selection.part }}.yml"\n',
        "roles/r/tasks/sub/left.yml": "- debug: msg=MERGED\n"})
    playbook = tmp_path / "pb.yml"
    extra = {"selection": {"other": "extra"}}
    args = ("-e", json.dumps(extra))
    expected = _ansible(playbook, *args)
    assert expected[0] == ["MERGED"]
    assert compile_playbook(str(playbook), extra_vars=extra)[1]["fallback_tasks"] == []
    assert _ansiroll(playbook, tmp_path, *args) == expected
    assert _ansible(playbook, *args, strategy="ansiroll.core.ansiroll") == expected


@pytest.mark.parametrize("prefix", ["", "./", "existing/../", "alias/../", "missing/../", "loop/../"])
def test_role_copy_with_dynamic_src_and_remote_src_bakes_role_files(tmp_path, prefix):
    dest = tmp_path / "dest.txt"
    _write(tmp_path, {"pb.yml": """
- hosts: localhost
  gather_facts: false
  vars: {name: app, flag: false}
  roles: [r]
""", "roles/r/tasks/main.yml": """
- copy: {src: "%s{{ name }}.conf", dest: "%s", remote_src: "{{ flag }}"}
- debug: msg="{{ lookup('file', '%s') }}"
""" % (prefix, dest, dest), "roles/r/files/app.conf": "CONTROLLER\n"})
    files = tmp_path / "roles/r/files"
    (files / "existing").mkdir()
    (files / "alias").symlink_to("existing", target_is_directory=True)
    (files / "loop").symlink_to("loop", target_is_directory=True)
    (files / "tree").symlink_to(".", target_is_directory=True)
    playbook = tmp_path / "pb.yml"
    expected = _ansible(playbook)
    if prefix in ("missing/../", "loop/../"):
        assert expected[1][3] == 1
        assert not dest.exists()
        result = _ansiroll(tmp_path / "pb.yml", tmp_path)
        assert result[1] == expected[1]
        assert not dest.exists()
    else:
        assert expected[0] == ["CONTROLLER"]
        assert dest.read_text() == "CONTROLLER\n"
        dest.unlink()
        assert _ansiroll(playbook, tmp_path) == expected
        assert dest.read_text() == "CONTROLLER\n"
        if prefix == "alias/../":
            source, _manifest = compile_playbook(str(playbook))
            copy = next(node for node in _task_nodes(_bundle_json(source)[0]["tasks"])
                        if node.get("action") == "copy")
            assert list(copy["_baked"]) == ["app.conf"]
            dest.unlink()
            assert _ansible(playbook, strategy="ansiroll.core.ansiroll") == expected


@pytest.mark.parametrize(("shared_dir", "prefix", "ending"), [
    ("roles/r/templates/shared", "sites/", ""),
    ("shared", "sites//./", ""),
    ("shared", "././sites/", "{% if staged %}.staging{% endif %}"),
    ("roles/r/templates/shared", "sites/{{ group }}/", ""),
    ("roles/r/templates/shared", "sites/{{ group }}./", ""),
])
def test_dynamic_role_template_bakes_symlinked_subdirectories(tmp_path, shared_dir, prefix, ending):
    destination = tmp_path / "rendered.txt"
    _write(tmp_path, {"pb.yml": """
- hosts: localhost
  gather_facts: false
  roles: [r]
""", "roles/r/tasks/main.yml": """
- set_fact: {selection: alias/app, group: '', staged: false}
- template: {src: "%s{{ selection }}%s.j2", dest: "%s"}
""" % (prefix, ending, destination),
        "roles/r/templates/sites/local.j2": "local\n",
        shared_dir + "/app.j2": "from the shared template\n{{ template_fullpath }}\n",
        shared_dir + "/unrelated.txt": "ordinary data\n",
        shared_dir + "/.private/hidden.j2": "hidden data\n"})
    templates = tmp_path / "roles/r/templates"
    shared = tmp_path / shared_dir
    (templates / "sites/alias").symlink_to(shared, target_is_directory=True)
    (templates / "sites/second").symlink_to(shared, target_is_directory=True)
    (templates / "sites/project").symlink_to(tmp_path, target_is_directory=True)
    (shared / "back").symlink_to(templates / "sites", target_is_directory=True)
    if shared_dir == "shared" and hasattr(os, "mkfifo"):
        os.mkfifo(shared / "blocked.j2")

    playbook = tmp_path / "pb.yml"
    expected = _ansible(playbook, returncode=0)
    expected_content = destination.read_text()
    assert expected_content.startswith("from the shared template\n")
    destination.unlink()
    artifact = tmp_path / "probe.py"
    subprocess.run([sys.executable, "-m", "ansiroll.cli", "compile", str(playbook), "-o", str(artifact)],
                   cwd=ROOT, env=_env(), capture_output=True, check=True, timeout=15)
    template = next(node for node in _task_nodes(_bundle_json(artifact.read_text())[0]["tasks"])
                    if node.get("action", "").endswith("template"))
    contents = set(template["_baked_direct_sources"])
    assert {"sites/alias/app.j2", "sites/second/app.j2"} <= contents
    assert not any(path.endswith(("/unrelated.txt", "/hidden.j2")) for path in contents)
    assert not any(path.startswith("sites/project/") for path in contents)
    assert _ansiroll(playbook, tmp_path, returncode=0) == expected
    assert destination.read_text() == expected_content

    destination.unlink()
    tasks = tmp_path / "roles/r/tasks/main.yml"
    tasks.write_text(tasks.read_text().replace("alias/app", "alias/../local"))
    assert _ansiroll(playbook, tmp_path, returncode=1)[1] == _ansible(playbook, returncode=2)[1]
    assert not destination.exists()


@pytest.mark.parametrize("action", ["copy", "unarchive"])
@pytest.mark.parametrize("source_layout", ["linked", "role", "absolute", "literal"])
def test_baked_role_file_preserves_binary_content(tmp_path, action, source_layout):
    import tarfile

    payload = b"one\r\ntwo\rthree\xff\n"
    destination = tmp_path / "output"
    extension = ".bin" if action == "copy" else ".tar"
    files = tmp_path / "roles/r/files"
    selection = "app"
    src = "sites/{{ selection }}" + extension
    source = files / "sites" / ("app" + extension)
    if source_layout == "linked":
        (files / "shared").mkdir(parents=True)
        (files / "sites").mkdir()
        (files / "sites/alias").symlink_to("../shared", target_is_directory=True)
        selection = "alias/app"
        source = files / "shared" / ("app" + extension)
    elif source_layout == "absolute":
        src = "{{ playbook_dir }}/assets/{{ selection }}" + extension
        source = tmp_path / "assets" / ("app" + extension)
    elif source_layout == "literal":
        src = "sites/app" + extension
    source.parent.mkdir(parents=True, exist_ok=True)
    _write(tmp_path, {"pb.yml": """
- hosts: localhost
  gather_facts: false
  roles: [r]
""", "roles/r/tasks/main.yml": """
- set_fact: {selection: "%s"}
- %s: {src: "%s", dest: "%s"}
""" % (selection, action, src, destination)})
    if action == "copy":
        source.write_bytes(payload)
        extracted = destination
    else:
        with tarfile.open(source, "w") as archive:
            member = tarfile.TarInfo("member.bin")
            member.size = len(payload)
            archive.addfile(member, io.BytesIO(payload))
        destination.mkdir()
        extracted = destination / "member.bin"

    playbook = tmp_path / "pb.yml"
    expected = _ansible(playbook, returncode=0)
    assert extracted.read_bytes() == payload
    extracted.unlink()
    assert _ansiroll(playbook, tmp_path, returncode=0) == expected
    assert extracted.read_bytes() == payload


def test_compiled_legacy_file_actions_embed_builtin_sources(tmp_path):
    payload = b"controller payload\x00\xff"
    (tmp_path / "source.bin").write_bytes(payload)
    archive = tmp_path / "source.zip"
    with zipfile.ZipFile(archive, "w") as zipped:
        zipped.writestr("inside.bin", payload)
    (tmp_path / "out").mkdir()
    playbook = tmp_path / "play.yml"
    playbook.write_text("""- hosts: localhost
  gather_facts: false
  tasks:
    - ansible.legacy.copy:
        src: source.bin
        dest: "{{ playbook_dir }}/copied.bin"
    - ansible.legacy.unarchive:
        src: source.zip
        dest: "{{ playbook_dir }}/out"
""")
    source, manifest = compile_playbook(str(playbook))
    assert manifest["fallback_tasks"] == []
    archive.unlink()
    (tmp_path / "source.bin").unlink()
    artifact = tmp_path / "compiled.py"
    artifact.write_text(source)
    result = subprocess.run([sys.executable, str(artifact)], cwd=tmp_path,
                            capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stdout + result.stderr
    assert (tmp_path / "copied.bin").read_bytes() == payload
    assert (tmp_path / "out/inside.bin").read_bytes() == payload


def test_compiled_legacy_unarchive_preserves_remote_module_override(tmp_path):
    library = tmp_path / "library"
    library.mkdir()
    (library / "unarchive.py").write_text("""#!/usr/bin/python
from ansible.module_utils.basic import AnsibleModule

module = AnsibleModule(argument_spec={"src": {}, "dest": {}, "remote_src": {"type": "bool"}})
module.exit_json(changed=False, msg="local module selected")
""")
    playbook = tmp_path / "play.yml"
    playbook.write_text("""- hosts: localhost
  gather_facts: false
  tasks:
    - ansible.legacy.unarchive: {src: absent-archive, dest: /tmp, remote_src: true}
      register: unpacked
    - assert:
        that: unpacked.msg == 'local module selected'
""")
    artifact = tmp_path / "compiled.py"
    compile_result = subprocess.run([sys.executable, "-m", "ansiroll.cli", "compile", str(playbook),
                                     "-o", str(artifact)], cwd=tmp_path, env=_env(),
                                    capture_output=True, text=True, timeout=60)
    assert compile_result.returncode == 0, compile_result.stdout + compile_result.stderr
    result = subprocess.run([sys.executable, str(artifact)], cwd=tmp_path,
                            capture_output=True, text=True, timeout=45)
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize("action", ["copy", "unarchive"])
def test_strategy_legacy_file_actions_preserve_local_plugins(tmp_path, action):
    from tests import ansible_playbook_command

    plugins = tmp_path / "action_plugins"
    plugins.mkdir()
    (plugins / (action + ".py")).write_text("""from ansible.plugins.action import ActionBase

class ActionModule(ActionBase):
    def run(self, tmp=None, task_vars=None):
        return {"changed": False, "msg": "local %s handled " + self._task.args["src"]}
""" % action)
    playbook = tmp_path / "play.yml"
    playbook.write_text("""- hosts: localhost
  gather_facts: false
  tasks:
    - ansible.legacy.ACTION: {src: absent-ACTION}
      register: selected
    - assert:
        that: selected.msg == 'local ACTION handled absent-ACTION'
""".replace("ACTION", action))
    cmd = ansible_playbook_command() + ["-i", "localhost,", "-c", "local", str(playbook)]
    for strategy in ("linear", "ansiroll.core.ansiroll"):
        result = subprocess.run(cmd, cwd=tmp_path,
                                env={**_env(), "ANSIBLE_COLLECTIONS_PATH": os.path.join(ROOT, "collections"),
                                     "ANSIBLE_STRATEGY": strategy},
                                capture_output=True, text=True, timeout=60)
        assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize("templated", [False, True])
def test_legacy_copy_preserves_inherited_write_options(tmp_path, monkeypatch, templated):
    from ansiroll.loader import _core_version, parse_playbook
    from ansiroll.runtime import Runtime

    default_action = "copy" if _core_version() < (2, 12) else "ansible.builtin.copy"
    defaults = '"{{ copy_defaults }}"' if templated else "{force: false, validate: 'fixture-validator %s'}"
    _write(tmp_path, {"source.txt": "fixture", "play.yml": """- hosts: localhost
  gather_facts: false
  vars: {copy_defaults: {force: false, validate: 'fixture-validator %s'}}
  module_defaults:
    DEFAULT_ACTION: DEFAULTS
  tasks:
    - ansible.legacy.copy: {src: source.txt, dest: unused.txt}
""".replace("DEFAULT_ACTION", default_action).replace("DEFAULTS", defaults)})
    plans, _ = parse_playbook(str(tmp_path / "play.yml"))
    runtime = Runtime({}, "", {"inventory_hostname": "localhost"}, on_result=lambda frame: None)
    seen = []

    def copy_file(task, args, *unused):
        seen.append((args.get("force"), args.get("validate")))
        return {"changed": False}

    monkeypatch.setattr(runtime, "_copy_single_file", copy_file)
    runtime.run_play(plans[0])
    assert not runtime.failed
    assert seen == [(False, "fixture-validator %s")]


@pytest.mark.parametrize("override", ["copy", "file", "stat", "slurp"])
def test_legacy_controller_copy_falls_back_for_stock_helper_overrides(tmp_path, monkeypatch, override):
    from ansiroll import loader
    from ansiroll.runtime import Runtime

    path = str(tmp_path / "local-helper.py")
    find_module = loader.find_module
    monkeypatch.setattr(loader, "find_module", lambda name: (path, name)
                        if name == "ansible.legacy." + override else find_module(name))
    _write(tmp_path, {"source.txt": "fixture", "play.yml": """- hosts: localhost
  gather_facts: false
  tasks:
    - ansible.legacy.copy: {src: source.txt, dest: unused.txt}
"""})
    plans, _ = loader.parse_playbook(str(tmp_path / "play.yml"))
    task = next(node for node in _task_nodes(plans[0]["tasks"]) if node["action"] == "ansible.legacy.copy")
    assert task["fallback"] and "override" in task["fallback_reason"]
    assert not task.get("_baked")
    runtime = Runtime({}, "", {"inventory_hostname": "localhost"}, on_result=lambda frame: None)
    monkeypatch.setattr(runtime, "_copy_single_file", lambda *_: pytest.fail("override bypassed during copy"))
    runtime.run_play(plans[0])
    assert runtime.failed


def test_strategy_respects_legacy_copy_slurp_override_in_diff(tmp_path, monkeypatch):
    monkeypatch.setenv("ANSIROLL_NATIVE_ONLY", "0")
    _write(tmp_path, {
        "library/slurp.py": """
from ansible.module_utils.basic import AnsibleModule

module = AnsibleModule(argument_spec={"src": {"type": "path", "aliases": ["path"]}})
module.exit_json(changed=False)
""",
        "source.txt": "fixture replacement\n",
        "play.yml": """- hosts: localhost
  gather_facts: false
  tasks:
    - ansible.legacy.copy:
        src: source.txt
        dest: "{{ playbook_dir }}/target.txt"
      register: copied
    - assert:
        that:
          - copied.diff[0].before is undefined
          - copied.diff[0].after | trim == 'fixture replacement'
""",
    })
    for strategy in ("linear", "ansiroll.core.ansiroll"):
        (tmp_path / "target.txt").write_text("fixture suppressed by slurp\n")
        _, recap = _ansible(tmp_path / "play.yml", "--diff", strategy=strategy, returncode=0)
        assert recap[:4] == (2, 1, 0, 0)


@pytest.mark.parametrize("target", ["localhost", "127.0.0.1", "::1", "{{ item }}"])
def test_strategy_delegated_legacy_copy_uses_the_controller_search_path(tmp_path, monkeypatch, target):
    monkeypatch.setenv("ANSIROLL_NATIVE_ONLY", "0")
    source = "selected controller input\n"
    remote_source = "remote source fixture\n"
    _write(tmp_path, {
        "files/input.txt": source,
        "input.txt": "working directory fixture\n",
        "remote-input.txt": remote_source,
        "play.yml": """- hosts: localhost
  connection: local
  gather_facts: false
  tasks:
    - ansible.legacy.copy:
        remote_src: true
        src: "{{ playbook_dir }}/remote-input.txt"
        dest: "{{ playbook_dir }}/remote-output.txt"
    - ansible.legacy.copy:
        src: input.txt
        dest: "{{ playbook_dir }}/controller-output.txt"
      delegate_to: TARGETLOOP
""".replace("TARGETLOOP", json.dumps(target) + ("\n      loop: [localhost]" if target == "{{ item }}" else "")),
    })
    for strategy in ("linear", "ansiroll.core.ansiroll"):
        _, recap = _ansible(tmp_path / "play.yml", strategy=strategy, returncode=0)
        assert recap[:4] == (2, 2, 0, 0)
        remote = tmp_path / "remote-output.txt"
        controller = tmp_path / "controller-output.txt"
        assert remote.read_text() == remote_source
        assert controller.read_text() == source
        remote.unlink()
        controller.unlink()


@pytest.mark.parametrize("keyword", ["check_mode", "diff"])
def test_strategy_delegated_legacy_copy_preserves_native_play_context(tmp_path, monkeypatch, keyword):
    from ansiroll.loader import _core_version

    if not (2, 16) <= _core_version() < (2, 17):
        pytest.skip("Core 2.16 copy reads the play context before task flag validation")
    monkeypatch.setenv("ANSIROLL_NATIVE_ONLY", "0")
    check = keyword == "check_mode"
    inherited = "false" if check else "true"
    play = """- hosts: localhost
  connection: local
  gather_facts: false
  tasks:
    - block:
        - ansible.legacy.copy:
            content: synthetic fixture
            dest: "{{ playbook_dir }}/copied.txt"
          delegate_to: localhost
          KEYWORD: "{{ omit }}"
          register: copied
      KEYWORD: INHERITED
""".replace("KEYWORD", keyword).replace("INHERITED", inherited)
    if not check:
        play += """    - assert:
        that: copied.diff | default([]) | length == 0
"""
    _write(tmp_path, {"play.yml": play})
    target = tmp_path / "copied.txt"
    for strategy in ("linear", "ansiroll.core.ansiroll"):
        if not check:
            target.write_text("initial synthetic fixture")
        _ansible(tmp_path / "play.yml", *(("--check",) if check else ()), strategy=strategy, returncode=0)
        if check:
            assert not target.exists(), strategy
        else:
            assert target.read_text() == "synthetic fixture"


def test_strategy_delegated_legacy_copy_resolves_controller_lookups_once(tmp_path, monkeypatch):
    monkeypatch.setenv("ANSIROLL_NATIVE_ONLY", "0")
    plugins = tmp_path / "controller-plugins"
    monkeypatch.setenv("ANSIBLE_LOOKUP_PLUGINS", str(plugins))
    source = "controller source\n"
    _write(tmp_path, {
        "files/source.txt": source,
        "files/present-route.txt": "localhost\n",
        "controller-plugins/fixture_controller_file.py": """
from pathlib import Path

from ansible.errors import AnsibleError
from ansible.plugins.lookup import LookupBase


class LookupModule(LookupBase):
    def run(self, terms, variables=None, **kwargs):
        with (Path(variables["playbook_dir"]) / "route-lookups").open("a") as log:
            log.write(terms[0] + "\\n")
        source = self.find_file_in_search_path(variables, "files", terms[0], ignore_missing=True)
        if source is None:
            raise AnsibleError("fixture route file is missing")
        return [Path(source).read_text().rstrip()]
""",
        "play.yml": """- hosts: localhost
  connection: local
  gather_facts: false
  tasks:
    - ansible.legacy.copy:
        src: source.txt
        dest: "{{ playbook_dir }}/{{ route.name }}.txt"
      delegate_to: "{{ lookup('fixture_controller_file', route_file, errors='ignore') | default(route.fallback, true) }}"
      ignore_errors: true
      vars:
        route_file: "{{ route.input }}"
      loop_control:
        loop_var: route
      loop:
        - {name: present, input: present-route.txt, fallback: fixture-nonlocal}
        - {name: absent, input: absent-route.txt, fallback: localhost}
        - {name: refused, input: refused-route.txt, fallback: fixture-nonlocal}
""",
    })
    _, recap = _ansible(tmp_path / "play.yml", strategy="ansiroll.core.ansiroll", returncode=0)
    assert recap == (1, 1, 0, 0, 0, 0, 1)
    assert (tmp_path / "present.txt").read_text() == source
    assert (tmp_path / "absent.txt").read_text() == source
    assert not (tmp_path / "refused.txt").exists()
    assert (tmp_path / "route-lookups").read_text().splitlines() == [
        "present-route.txt", "absent-route.txt", "refused-route.txt",
    ]


@pytest.mark.parametrize("case", ["explicit", "templated", "local-module", "missing-module"])
def test_legacy_remote_copy_dispatches_original_module_arguments(tmp_path, monkeypatch, case):
    from ansiroll import loader
    from ansiroll.runtime import Runtime

    templated = case in ("templated", "local-module")
    default_action = "copy" if loader._core_version() < (2, 12) else "ansible.builtin.copy"
    source_modifiers = ("""  module_defaults:
    DEFAULT_ACTION: '{{ source_options }}'
""".replace("DEFAULT_ACTION", default_action) if templated else "")
    remote_arg = "" if templated else ", remote_src: true"
    _write(tmp_path, {"play.yml": """- hosts: localhost
  gather_facts: false
  vars: {source_options: {remote_src: true}}
""" + source_modifiers + """  tasks:
    - ansible.legacy.copy: {src: target.txt, dest: unused.txt, decrypt: trueREMOTE_ARG}
""".replace("REMOTE_ARG", remote_arg)})
    action = "ansible.legacy.copy"
    if case == "local-module":
        find_module = loader.find_module
        monkeypatch.setattr(loader, "find_module", lambda name: (str(tmp_path / "local-copy.py"), name)
                            if name == action else find_module(name))
    plans, actions = loader.parse_playbook(str(tmp_path / "play.yml"))
    assert action in actions
    task = next(node for node in _task_nodes(plans[0]["tasks"]) if node["action"] == action)
    modules = {"ansible.builtin.copy": {"module_fqn": "ansible.modules.copy"}}
    if case != "missing-module":
        modules[action] = {"module_fqn": "ansible.modules.copy"}
    if case == "local-module":
        modules[action]["module_fqn"] = "ansible.modules.local_copy"
        assert task["fallback"] and "override" in task["fallback_reason"]
    runtime = Runtime(modules, "", {"inventory_hostname": "localhost"}, on_result=lambda frame: None)
    seen = []

    def run_module(name, args, become=False):
        seen.append((name, args["remote_src"], args.get("decrypt")))
        return {"changed": False}

    monkeypatch.setattr(runtime, "run_module", run_module)
    runtime.run_play(plans[0])
    assert runtime.failed is (case == "missing-module")
    expected_decrypt = True if case == "local-module" else None
    assert seen == ([] if case == "missing-module" else [(action, True, expected_decrypt)])


@pytest.mark.parametrize("override", [False, True], ids=["builtin", "local-module"])
def test_compile_legacy_remote_copy_passes_decrypt_only_to_local_modules(tmp_path, override):
    header = """- hosts: localhost
  connection: local
  gather_facts: false
  tasks:
"""
    builtin_copy = """    - ansible.builtin.copy:
        content: builtin copy fixture
        dest: "{{ playbook_dir }}/builtin.txt"
"""
    remote_copy = """    - ansible.legacy.copy:
        src: "{{ playbook_dir }}/fixture.txt"
        dest: "{{ playbook_dir }}/copied.txt"
        remote_src: true
        decrypt: true
"""
    files = {
        "fixture.txt": "remote source fixture\n",
        "play.yml": header + builtin_copy + remote_copy,
    }
    if override:
        files["native.yml"] = header + remote_copy
        files["library/copy.py"] = """
from pathlib import Path

from ansible.module_utils.basic import AnsibleModule


module = AnsibleModule(argument_spec={
    "src": {"type": "path", "required": True},
    "dest": {"type": "path", "required": True},
    "remote_src": {"type": "bool", "required": True},
    "decrypt": {"type": "bool", "required": True},
})
assert module.params["remote_src"] and module.params["decrypt"]
source = Path(module.params["src"]).read_text()
Path(module.params["dest"]).write_text("local override: " + source)
module.exit_json(changed=True)
"""
    _write(tmp_path, files)
    if override:
        _, native_recap = _ansible(tmp_path / "native.yml", strategy="linear", returncode=0)
        assert native_recap[:4] == (1, 1, 0, 0)
        target = tmp_path / "copied.txt"
        assert target.read_text() == "local override: " + files["fixture.txt"]
        target.unlink()
    _, recap = _ansiroll(tmp_path / "play.yml", tmp_path, returncode=0)
    assert recap[:4] == (2, 2, 0, 0)
    assert (tmp_path / "builtin.txt").read_text() == "builtin copy fixture"
    output = (tmp_path / "copied.txt").read_text()
    assert output == ("local override: " if override else "") + files["fixture.txt"]


def test_absolute_legacy_copy_rejects_nonregular_opened_candidate(tmp_path, monkeypatch):
    from ansiroll import loader

    source = tmp_path / "assets" / "fixture.txt"
    source.parent.mkdir()
    source.write_text("fixture")
    original_open = os.open
    checked = []

    def source_open(path, flags, *args, **kwargs):
        if path == str(source) or path == source.name and kwargs.get("dir_fd") is not None:
            checked.append(flags)
            return original_open(os.devnull, flags, *args, **kwargs)
        return original_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", source_open)
    node = {"action": "ansible.legacy.copy"}
    pattern = str(source.parent / "{{ name }}")
    assert loader._bake_absolute_tree(node, pattern, str(tmp_path), True, newline="")
    assert len(checked) == 1 and checked[0] & os.O_NONBLOCK
    assert "not a regular file" in node["_baked"][str(source)]["__ansiroll_source_error__"]
    assert not node.get("_baked_meta")


@pytest.mark.parametrize("busy", [False, True], ids=["opens", "retries"])
def test_absolute_legacy_copy_opens_validated_canonical_path(tmp_path, monkeypatch, busy):
    from ansiroll import loader

    folder = tmp_path / "assets"
    folder.mkdir()
    source = folder / "source.bin"
    source.write_text("fixture")
    alias = folder / "alias.txt"
    alias.symlink_to(source.name)
    original = loader._open_linked_role_source
    opened = []

    def record(path):
        opened.append(path)
        if busy and len(opened) == 1:
            raise BlockingIOError(errno.EWOULDBLOCK, "synthetic transient lease")
        return original(path)

    monkeypatch.setattr(loader, "_open_linked_role_source", record)
    monkeypatch.setattr(loader.time, "sleep", lambda _: None)
    node = {"action": "ansible.legacy.copy"}
    assert loader._bake_absolute_tree(node, str(folder / "{{ name }}.txt"), str(tmp_path), True, newline="")
    assert opened == [str(source)] * (2 if busy else 1)
    assert node["_baked"] == {str(alias): "fixture"}


@pytest.mark.parametrize("case", [
    "skipped-source", "invalid-source", "async", "invalid-dest", "skipped-read", "failed-read", "nonregular-read",
])
def test_legacy_copy_rejects_invalid_operation_before_transfer(tmp_path, monkeypatch, case):
    from ansiroll import loader
    from ansiroll.runtime import Runtime

    skipped = case.startswith("skipped-")
    modifiers = "      when: false\n" if skipped else ""
    if case == "async":
        modifiers = "      async: 10\n      poll: 0\n"
    src = "123" if case.endswith("-source") else "source.txt"
    dest = "123" if case == "invalid-dest" else "unused.txt"
    _write(tmp_path, {"source.txt": "fixture", "play.yml": """- hosts: localhost
  gather_facts: false
  tasks:
    - ansible.legacy.copy: {src: SRC, dest: DEST}
""".replace("SRC", src).replace("DEST", dest) + modifiers})

    if case in ("skipped-read", "failed-read"):
        original_open = os.open

        def source_open(path, *args, **kwargs):
            if path == str(tmp_path / "source.txt"):
                raise PermissionError("fixture source is not readable")
            return original_open(path, *args, **kwargs)

        monkeypatch.setattr(os, "open", source_open)
    if case == "nonregular-read":
        import stat

        source_info = (tmp_path / "source.txt").stat()
        original_fstat, original_fdopen = os.fstat, os.fdopen

        def source_fstat(fd):
            info = original_fstat(fd)
            if os.path.samestat(source_info, info):
                fields = list(info)
                fields[stat.ST_MODE] = stat.S_IFIFO
                return os.stat_result(fields)
            return info

        def checked_fdopen(fd, *args, **kwargs):
            assert not os.path.samestat(source_info, original_fstat(fd))
            return original_fdopen(fd, *args, **kwargs)

        monkeypatch.setattr(os, "fstat", source_fstat)
        monkeypatch.setattr(os, "fdopen", checked_fdopen)
    plans, _ = loader.parse_playbook(str(tmp_path / "play.yml"))
    frames = []
    runtime = Runtime({}, "", {"inventory_hostname": "localhost"}, on_result=frames.append)
    monkeypatch.setattr(runtime, "_copy_single_file", lambda *_: pytest.fail("invalid copy reached transfer"))
    runtime.run_play(plans[0])
    assert runtime.failed is (not skipped)
    if skipped:
        assert frames[-1]["status"] == "skipped"
    else:
        expected = {
            "async": "does not support async",
            "invalid-source": "src must be a string",
            "invalid-dest": "dest must be a string",
            "failed-read": "fixture source is not readable",
            "nonregular-read": "is not a regular file",
        }
        assert expected[case] in frames[-1]["result"]["msg"]


def test_dynamic_role_template_limits_dot_prefix_to_action_directories(tmp_path):
    _write(tmp_path, {"pb.yml": """
- hosts: localhost
  gather_facts: false
  roles: [r]
""", "roles/r/tasks/main.yml": """
- set_fact: {selection: local}
- template: {src: "./{{ selection }}.j2", dest: "unused"}
""", "roles/r/templates/local.j2": "ordinary template\n",
        "roles/r/private/shared/app.j2": "unrelated template\n"})
    private = tmp_path / "roles/r/private"
    (private / "bare").mkdir()
    (private / "bare/alias").symlink_to("../shared", target_is_directory=True)
    source, _manifest = compile_playbook(str(tmp_path / "pb.yml"))
    template = next(node for node in _task_nodes(_bundle_json(source)[0]["tasks"])
                    if node.get("action", "").endswith("template"))
    assert "local.j2" in template["_baked"]
    assert "private/bare/alias/app.j2" not in (template.get("_baked_direct_sources") or {})


def test_dynamic_role_template_preserves_earlier_regular_directory(tmp_path):
    destination = tmp_path / "rendered.txt"
    _write(tmp_path, {"pb.yml": """
- hosts: localhost
  gather_facts: false
  roles: [r]
""", "roles/r/tasks/main.yml": """
- set_fact: {selection: alias/../app}
- template: {src: "sites/{{ selection }}.j2", dest: "%s"}
""" % destination, "roles/r/templates/sites/app.j2": "role template\n",
        "shared/unused.txt": "shared data\n"})
    (tmp_path / "roles/r/templates/sites/alias").mkdir()
    (tmp_path / "templates/sites").mkdir(parents=True)
    (tmp_path / "templates/sites/alias").symlink_to(tmp_path / "shared", target_is_directory=True)

    playbook = tmp_path / "pb.yml"
    expected = _ansible(playbook, returncode=0)
    destination.unlink()
    assert _ansiroll(playbook, tmp_path, returncode=0) == expected
    assert destination.read_text() == "role template\n"


@pytest.mark.parametrize(("fallbacks", "alias"), [
    ("regular", "alias"), ("linked", "alias"), ("filtered", "alias"), ("filtered", ".alias"),
])
def test_dynamic_role_template_does_not_replace_a_filtered_earlier_source(tmp_path, fallbacks, alias):
    project = tmp_path / "project"
    destination = project / "rendered.txt"
    _write(project, {"pb.yml": """
- hosts: localhost
  gather_facts: false
  roles: [r]
""", "roles/r/tasks/main.yml": """
- set_fact: {selection: %s/app}
- template: {src: "sites/{{ selection }}.j2", dest: "%s"}
""" % (alias, destination), "roles/r/templates/.private/app.j2": "earlier source\n",
        "roles/r/templates/sites/local.j2": "valid source\n"})
    (project / "roles/r/templates/sites" / alias).symlink_to("../.private", target_is_directory=True)
    if fallbacks == "regular":
        _write(project, {"templates/sites/alias/app.j2": "later source\n",
                         "sites/alias/app.j2": "controller working directory source\n"})
    else:
        target_root = tmp_path if fallbacks == "filtered" else project
        for parent, target in (("templates/sites", "later"), ("sites", "working")):
            path = project / parent
            path.mkdir(parents=True)
            _write(target_root / target, {"app.j2": "%s source\n" % target})
            (path / alias).symlink_to(target_root / target, target_is_directory=True)

    playbook = project / "pb.yml"
    _ansible(playbook, returncode=0)
    assert destination.read_text() == "earlier source\n"
    destination.unlink()
    _ansiroll(playbook, tmp_path, returncode=1)
    assert not destination.exists()
    _ansible(playbook, strategy="ansiroll.core.ansiroll", returncode=2)
    assert not destination.exists()


@pytest.mark.parametrize("name", ["generated", ".generated"])
@pytest.mark.parametrize("linked_root", [False, True])
def test_dynamic_role_template_fetches_generated_source_when_filtered_alias_is_empty(tmp_path, name, linked_root):
    project = tmp_path / "project"
    generated = project / ("sites/alias/%s.j2" % name)
    destination = project / "output.txt"
    _write(project, {"pb.yml": """
- hosts: localhost
  gather_facts: false
  roles: [r]
""", "roles/r/tasks/main.yml": """
- copy: {content: generated, dest: "%s"}
- set_fact: {selection: alias/%s}
- template: {src: "sites/{{ selection }}.j2", dest: "%s"}
""" % (generated, name, destination), "roles/r/templates/sites/local.j2": "ordinary template\n"})
    generated.parent.mkdir(parents=True)
    excluded = tmp_path / "excluded"
    excluded.mkdir()
    (project / "roles/r/templates/sites/alias").symlink_to(excluded, target_is_directory=True)

    root = tmp_path / "linked" if linked_root else project
    if linked_root:
        root.symlink_to(project, target_is_directory=True)
    playbook = root / "pb.yml"
    expected = _ansible(playbook, returncode=0)
    assert destination.read_text() == "generated"
    generated.unlink()
    destination.unlink()
    assert _ansible(playbook, strategy="ansiroll.core.ansiroll", returncode=0) == expected
    assert destination.read_text() == "generated"


@pytest.mark.parametrize(("source", "selection", "alias", "target", "file_path"), [
    ("sites/{{ selection }}.j2", "alias/app", "alias", ".", "sites/app.j2"),
    ("sites/{{ selection }}.j2", "alias/alias/app", "alias", ".", "sites/app.j2"),
    ("sites/{{ selection }}.j2", "alias/sub/app", "alias", ".", "sites/sub/app.j2"),
    ("sites/{{ selection }}../app.j2", "client", "client..", "../shared", "shared/app.j2"),
])
def test_dynamic_role_template_resolves_finite_link_paths(tmp_path, source, selection, alias, target, file_path):
    templates = tmp_path / "roles/r/templates"
    _write(tmp_path, {"pb.yml": """
- hosts: localhost
  gather_facts: false
  roles: [r]
""", "roles/r/tasks/main.yml": """
- set_fact: {selection: "%s"}
- template: {src: "%s", dest: "output.txt"}
""" % (selection, source), "roles/r/templates/" + file_path: "linked template\n"})
    (templates / "sites").mkdir(exist_ok=True)
    (templates / "sites" / alias).symlink_to(target, target_is_directory=True)

    playbook = tmp_path / "pb.yml"
    expected = _ansible(playbook, returncode=0)
    destination = tmp_path / "output.txt"
    destination.unlink()
    assert _ansiroll(playbook, tmp_path, returncode=0) == expected
    assert destination.read_text() == "linked template\n"


@pytest.mark.parametrize(("source", "variables"), [
    ("sites/.{{ extra }}app.j2", {"extra": "/alias/"}),
    ("sites/{{ a }}.{{ b }}.{{ c }}app.j2", {"a": "alias/", "b": "/", "c": "/"}),
])
def test_dynamic_role_template_normalizes_computed_dot_components(tmp_path, source, variables):
    _write(tmp_path, {"pb.yml": """
- hosts: localhost
  gather_facts: false
  roles: [r]
""", "roles/r/tasks/main.yml": """
- set_fact: %s
- template: {src: "%s", dest: output.txt}
""" % (json.dumps(variables), source), "roles/r/templates/shared/app.j2": "linked template\n"})
    sites = tmp_path / "roles/r/templates/sites"
    sites.mkdir()
    (sites / "alias").symlink_to("../shared", target_is_directory=True)

    playbook = tmp_path / "pb.yml"
    expected = _ansible(playbook, returncode=0)
    destination = tmp_path / "output.txt"
    assert destination.read_text() == "linked template\n"
    destination.unlink()
    assert _ansiroll(playbook, tmp_path, returncode=0) == expected
    assert destination.read_text() == "linked template\n"


@pytest.mark.parametrize("depth", [0, 11])
def test_dynamic_role_template_reaches_later_search_root_with_cyclic_aliases(tmp_path, depth):
    directory = "/".join(["nested"] * depth + ["alias"])
    _write(tmp_path, {"pb.yml": """
- hosts: localhost
  gather_facts: false
  roles: [r]
""", "roles/r/tasks/main.yml": """
- set_fact: {selection: %s/app}
- template: {src: "sites/{{ selection }}.j2", dest: output.txt}
""" % directory, "roles/r/templates/sites/local.txt": "unrelated\n", "shared/app.j2": "linked template\n"})
    earlier = tmp_path / "roles/r/templates/sites"
    for name in ("cycle_a", "cycle_b"):
        (earlier / name).symlink_to(".", target_is_directory=True)
    alias = tmp_path / "templates/sites" / directory
    alias.parent.mkdir(parents=True)
    alias.symlink_to(tmp_path / "shared", target_is_directory=True)

    playbook = tmp_path / "pb.yml"
    expected = _ansible(playbook, returncode=0)
    destination = tmp_path / "output.txt"
    assert destination.read_text() == "linked template\n"
    destination.unlink()
    assert _ansiroll(playbook, tmp_path, returncode=0) == expected
    assert destination.read_text() == "linked template\n"


@pytest.mark.parametrize(("prefix", "linked_first", "dynamic_subdir"), [
    ("", False, False), ("./", True, False), ("", True, False), ("", None, False), ("./", None, False),
    ("", None, True), ("./", None, True), ("", True, True), ("./", True, True),
])
def test_dynamic_role_template_uses_core_search_order_for_explicit_subdir(tmp_path, prefix, linked_first, dynamic_subdir):
    destination = tmp_path / "rendered.txt"
    selection = prefix + "templates/sites/alias/app" if dynamic_subdir else "alias/app"
    source = "{{ selection }}.j2" if dynamic_subdir else prefix + "templates/sites/{{ selection }}.j2"
    _write(tmp_path, {"pb.yml": """
- hosts: localhost
  gather_facts: false
  roles: [r]
""", "roles/r/tasks/main.yml": """
- set_fact: {selection: "%s"}
- template: {src: "%s", dest: "%s"}
""" % (selection, source, destination), "roles/r/templates/shared/app.j2": "linked path\n"})
    templates = tmp_path / "roles/r/templates"
    normal, prepended = templates / "sites", templates / "templates/sites"
    linked, regular = (normal, prepended) if linked_first else (prepended, normal)
    linked.mkdir(parents=True)
    if linked_first is None:
        (linked / "alias").mkdir()
        (linked / "alias/app.j2").write_text("other regular path\n")
    else:
        (linked / "alias").symlink_to(templates / "shared", target_is_directory=True)
    (regular / "alias").mkdir(parents=True)
    (regular / "alias/app.j2").write_text("regular path\n")

    playbook = tmp_path / "pb.yml"
    expected = _ansible(playbook, returncode=0)
    expected_source = destination.read_text()
    destination.unlink()
    assert _ansiroll(playbook, tmp_path, returncode=0) == expected
    assert destination.read_text() == expected_source


@pytest.mark.parametrize("prefix", ["", "./"])
def test_dynamic_role_template_bakes_only_renderable_action_prefix(tmp_path, prefix):
    _write(tmp_path, {"pb.yml": """
- hosts: localhost
  gather_facts: false
  roles: [r]
""", "roles/r/tasks/main.yml": """
- set_fact: {selection: alias/app}
- template: {src: "%stemplates/sites/{{ selection }}.j2", dest: output.txt}
""" % prefix, "shared/first/app.j2": "direct template\n", "shared/second/app.j2": "prefixed template\n"})
    templates = tmp_path / "roles/r/templates"
    for parent, target in (("sites", "first"), ("templates/sites", "second")):
        directory = templates / parent
        directory.mkdir(parents=True)
        (directory / "alias").symlink_to(tmp_path / "shared" / target, target_is_directory=True)

    source, _manifest = compile_playbook(str(tmp_path / "pb.yml"))
    template = next(node for node in _task_nodes(_bundle_json(source)[0]["tasks"])
                    if node.get("action", "").endswith("template"))
    assert set(template["_baked_direct_sources"]) == {prefix + "templates/sites/alias/app.j2"}


def test_linked_template_spelling_takes_precedence_over_ordinary_blocker(tmp_path):
    _write(tmp_path, {"pb.yml": """
- hosts: localhost
  gather_facts: false
  roles: [r]
""", "roles/r/tasks/main.yml": """
- set_fact: {selection: templates/sites/alias/app}
- template: {src: "{{ selection }}.j2", dest: output.txt}
""", "roles/r/templates/shared/app.j2": "linked winner\n",
        "templates/templates/sites/alias/app.j2": "later regular file\n"})
    templates = tmp_path / "roles/r/templates"
    (templates / "templates/sites/alias/app.j2").mkdir(parents=True)
    (templates / "sites").mkdir()
    (templates / "sites/alias").symlink_to("../shared", target_is_directory=True)

    playbook = tmp_path / "pb.yml"
    destination = tmp_path / "output.txt"
    expected = _ansible(playbook)
    contents = destination.read_text() if destination.exists() else None
    if contents is not None:
        destination.unlink()
    assert _ansiroll(playbook, tmp_path) == expected
    assert (destination.read_text() if destination.exists() else None) == contents


def test_unbaked_direct_template_does_not_use_a_shadowed_ordinary_payload():
    from ansiroll.runtime import Runtime

    source = "templates/sites/alias/app.j2"
    node = {"_baked_tree": "templates", "_baked_direct_sources": {source: None},
            "_baked_tree_shadowed": {source: [0, 1]},
            "_baked_tree_roots": [([], {}, {}, {source: source}), ([], {}, {source: True}, {})]}
    assert Runtime._baked_source_key(node, source) is None


def test_role_source_controller_fetch_distinguishes_rejections_from_misses():
    from ansiroll.runtime import Runtime

    calls = []

    def controller_source(*args):
        calls.append(args)
        return {}

    runtime = Runtime.__new__(Runtime)
    runtime.controller_source_fn = controller_source
    task = {"action": "template", "_baked_tree": "templates", "runtime_id": "role-task",
            "_baked_direct_sources": {"excluded.j2": None},
            "_baked_tree_traversal": [
                ("/role/templates", ["elsewhere", "elsewhere/sub"], {"branch": "elsewhere/sub"},
                 {"elsewhere/fresh.j2": True, "elsewhere/nonregular.j2": True, "nonregular.j2": True},
                 {}, {}, False),
            ]}
    for src in ("excluded.j2", "fresh.j2", "branch/../fresh.j2", "branch/../nonregular.j2"):
        result = runtime._run_file_action("template", task, {"src": src, "dest": "output"}, {})
        assert result["failed"]
    assert calls == [("fresh.j2", "role-task"), ("branch/../fresh.j2", "role-task")]


def test_direct_role_directory_source_can_be_revalidated(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from ansiroll import loader
    from ansiroll.runtime import Runtime

    earlier, later = tmp_path / "earlier", tmp_path / "later"
    _write(later, {"app.j2": "later"})
    (earlier / "app.j2").mkdir(parents=True)
    monkeypatch.setattr(loader, "_search_dirs", lambda *args, **kwargs: [(str(later), True)])
    task = SimpleNamespace(_role=object(), _loader=object())
    monkeypatch.setattr(loader, "_find_role_source_path",
                        lambda task, subdir, relative: str(earlier / relative))
    node = {"action": "template", "runtime_id": "role-task"}
    assert loader._bake_search_tree(node, task, str(tmp_path), "templates", "{{ name }}.j2")
    assert Runtime._baked_source_key(node, "app.j2") == "\0live"


def test_unarchive_fetches_live_role_source_with_task_scope():
    from ansiroll.runtime import Runtime

    calls = []
    payload = b"archive fixture\x00\xff"

    def controller_source(src, task_id):
        calls.append((src, task_id))
        return {"data": payload}

    runtime = Runtime.__new__(Runtime)
    runtime.controller_source_fn = controller_source
    runtime.native_only = False
    task = {
        "action": "unarchive",
        "runtime_id": "role-task",
        "_baked_tree": "files",
        "_baked_direct_sources": {"app.tar": "\0live", "excluded.tar": None},
    }
    assert runtime._baked_module_source(task, {"src": "app.tar"}) == payload
    assert runtime._baked_module_source(task, {"src": "app.tar", "remote_src": True}) is None
    with pytest.raises(RuntimeError, match="was not baked"):
        runtime._baked_module_source(task, {"src": "excluded.tar"})
    assert calls == [("app.tar", "role-task")]


@pytest.mark.parametrize("role_lookup", [False, True])
def test_unarchive_native_only_rejects_controller_archive_reads(role_lookup):
    from ansiroll.runtime import Runtime

    def controller_source(*args, **kwargs):
        pytest.fail("native-only mode must reject the read before contacting the controller")

    runtime = Runtime.__new__(Runtime)
    runtime.controller_source_fn = controller_source
    runtime.native_only = True
    task = {"action": "unarchive", "_baked_tree": "files", "runtime_id": "archive-task",
            "_baked": {"baked.tar": b"baked fixture"}, "_live_archive_source": True}
    if role_lookup:
        task["_baked_direct_sources"] = {"live.tar": "\0live"}

    with pytest.raises(RuntimeError, match="native-only mode rejected live controller archive"):
        runtime._baked_module_source(task, {"src": "live.tar"})
    assert runtime._baked_module_source(task, {"src": "live.tar", "remote_src": True}) is None
    assert runtime._baked_module_source(task, {"src": "baked.tar"}) == b"baked fixture"


def test_dynamic_role_template_preserves_dot_prefixed_tilde(tmp_path):
    _write(tmp_path, {"pb.yml": """
- hosts: localhost
  gather_facts: false
  roles: [r]
""", "roles/r/tasks/main.yml": """
- set_fact: {name: draft}
- template: {src: "./~{{ name }}.j2", dest: "output.txt"}
""", "roles/r/templates/~draft.j2": "from the role\n"})
    playbook = tmp_path / "pb.yml"
    expected = _ansible(playbook, returncode=0)
    destination = tmp_path / "output.txt"
    destination.unlink()
    assert _ansiroll(playbook, tmp_path, returncode=0) == expected
    assert destination.read_text() == "from the role\n"


@pytest.mark.parametrize("prefix", ["", "./"])
def test_dynamic_role_template_resolves_action_prefix_with_only_linked_source(tmp_path, prefix):
    _write(tmp_path, {"pb.yml": """
- hosts: localhost
  gather_facts: false
  roles: [r]
""", "roles/r/tasks/main.yml": """
- set_fact: {selection: "%stemplates/sites/alias/app"}
- template: {src: "{{ selection }}.j2", dest: "output.txt"}
""" % prefix, "roles/r/templates/shared/app.j2": "linked source\n{{ template_fullpath }}\n"})
    sites = tmp_path / "roles/r/templates/sites"
    sites.mkdir(parents=True)
    (sites / "alias").symlink_to("../shared", target_is_directory=True)

    playbook = tmp_path / "pb.yml"
    expected = _ansible(playbook, returncode=0)
    destination = tmp_path / "output.txt"
    expected_content = destination.read_text()
    assert expected_content.startswith("linked source\n")
    destination.unlink()
    assert _ansiroll(playbook, tmp_path, returncode=0) == expected
    assert destination.read_text() == expected_content


@pytest.mark.parametrize("selection", ["app", "templates/app", "templates//app"])
def test_dynamic_role_template_reuses_asset_under_linked_action_root(tmp_path, selection):
    _write(tmp_path, {"pb.yml": """
- hosts: localhost
  gather_facts: false
  roles: [r]
""", "roles/r/tasks/main.yml": """
- set_fact: {selection: %s}
- template: {src: "{{ selection }}.j2", dest: "output.txt"}
""" % selection, "roles/r/shared/app.j2": "linked template\n{{ template_fullpath }}\n"})
    role = tmp_path / "roles/r"
    (role / "templates").symlink_to("shared", target_is_directory=True)

    playbook = tmp_path / "pb.yml"
    expected = _ansible(playbook, returncode=0)
    destination = tmp_path / "output.txt"
    expected_content = destination.read_text()
    assert expected_content.startswith("linked template\n")
    destination.unlink()
    assert _ansiroll(playbook, tmp_path, returncode=0) == expected
    assert destination.read_text() == expected_content
    template = next(node for node in _task_nodes(_bundle_json((tmp_path / "compiled.py").read_text())[0]["tasks"])
                    if node.get("action", "").endswith("template"))
    assert template["_baked_direct_sources"]["templates/app.j2"] == "app.j2"
    assert set(template["_baked"]) == {"app.j2"}


def test_dynamic_role_template_bakes_a_symlink_crossed_by_the_scan_prefix(tmp_path):
    _write(tmp_path, {"pb.yml": """
- hosts: localhost
  gather_facts: false
  roles: [r]
""", "roles/r/tasks/main.yml": """
- template:
    src: "{% set stem = 'app' %}sites/alias/{{ stem }}.j2"
    dest: output.txt
""", "shared/app.j2": "linked template\n", "roles/r/templates/sites/unused": ""})
    alias = tmp_path / "roles/r/templates/sites/alias"
    alias.symlink_to(tmp_path / "shared", target_is_directory=True)

    playbook = tmp_path / "pb.yml"
    expected = _ansible(playbook, returncode=0)
    destination = tmp_path / "output.txt"
    destination.unlink()
    assert _ansiroll(playbook, tmp_path, returncode=0) == expected
    assert destination.read_text() == "linked template\n"


def test_dynamic_role_template_keeps_link_budget_after_a_fixed_prefix(tmp_path):
    _write(tmp_path, {"pb.yml": """
- hosts: localhost
  gather_facts: false
  roles: [r]
""", "roles/r/tasks/main.yml": """
- set_fact: {selection: nested/app}
- template: {src: "sites/alias/{{ selection }}.j2", dest: output.txt}
""", "roles/r/templates/sites/unused": "", "shared/nested/app.j2": "linked template\n"})
    prefix = tmp_path / "shared/prefix"
    prefix.mkdir()
    for index in range(4095):
        (prefix / ("dir-%d" % index)).mkdir()
    (prefix / "nested").symlink_to("../nested", target_is_directory=True)
    (tmp_path / "roles/r/templates/sites/alias").symlink_to(prefix, target_is_directory=True)

    playbook = tmp_path / "pb.yml"
    expected = _ansible(playbook, returncode=0)
    destination = tmp_path / "output.txt"
    destination.unlink()
    assert _ansiroll(playbook, tmp_path, returncode=0) == expected
    assert destination.read_text() == "linked template\n"


@pytest.mark.parametrize(("source", "unrelated_alias"), [
    ("sites/{{ 'blue/' + name }}.j2", "aaa"),
    ("sites/{{ 'aaa' if use_aaa else 'blue/nested/app' }}.j2", "aaa.j2.bak"),
])
def test_dynamic_role_template_excludes_unrelated_aliases_from_the_visit_budget(tmp_path, source, unrelated_alias):
    _write(tmp_path, {"pb.yml": """
- hosts: localhost
  gather_facts: false
  roles: [r]
""", "roles/r/tasks/main.yml": """
- set_fact: {name: nested/app, use_aaa: false}
- template: {src: "%s", dest: output.txt}
""" % source, "shared/leaf/app.j2": "linked template\n"})
    sites = tmp_path / "roles/r/templates/sites"
    sites.mkdir(parents=True)
    blue = tmp_path / "shared/blue"
    blue.mkdir()
    (blue / "nested").symlink_to("../leaf", target_is_directory=True)
    (sites / "blue").symlink_to(blue, target_is_directory=True)
    unrelated = tmp_path / "unrelated"
    unrelated.mkdir()
    for index in range(4095):
        (unrelated / ("dir-%d" % index)).mkdir()
    (sites / unrelated_alias).symlink_to(unrelated, target_is_directory=True)

    playbook = tmp_path / "pb.yml"
    expected = _ansible(playbook, returncode=0)
    destination = tmp_path / "output.txt"
    destination.unlink()
    assert _ansiroll(playbook, tmp_path, returncode=0) == expected
    assert destination.read_text() == "linked template\n"


@pytest.mark.parametrize(("src", "matched", "excluded"), [
    ("sites/{{ 'a' + ('li' + 'as') }}/app.j2", "alias/app.j2", "report-alias/app.j2"),
    ("sites/{{ 'alias/' + name }}.j2", "alias/app.j2", "report-alias/app.j2"),
    ("sites/{{ 'report-' + group }}/app.j2", "report-alias/app.j2", "alias/app.j2"),
    ("sites/{{ group + '-alias/app' }}.j2", "report-alias/app.j2", "alias/app.j2"),
    ("sites/report-{{ name }}{% if staged %}.staging{% endif %}.j2",
     "report-alias/app.j2", "alias/other.j2"),
    ("sites/{{ group }}/app.j2", "alias/app.j2", "alias/not-app.j2"),
    ("sites/{{ group }}/app.j2{% set unused = true %}", "alias/app.j2", "alias/not-app.j2"),
    ("sites/{{ group }}{% set stem = 'app' %}/{{ stem }}.j2",
     "alias/app.j2", "alias/not-app.j2"),
    ("sites/{{ group }}{% set stem %}app{% endset %}/{{ stem }}.j2",
     "alias/app.j2", "alias/not-app.j2"),
    ("{% set unused %}{% for value in [1] %}discard{% endfor %}{% endset %}sites/{{ group }}/app.j2",
     "alias/app.j2", "alias/not-app.j2"),
    ("sites/{{ group }}/{% set folder %}{% for value in [] %}{{ value }}{% endfor %}{% endset %}{{ folder }}/app.j2",
     "alias/app.j2", "alias/not-app.j2"),
    ("sites/{{ ('staging/' if staged) ~ group }}/app.j2", "alias/app.j2", "alias/not-app.j2"),
    ("sites/{{ 'staging/' if staged }}{{ group }}/app.j2", "alias/app.j2", "alias/not-app.j2"),
    ("sites/{{ group }}/{% if staged %}stage{% endif %}//app.j2", "alias/app.j2", "alias/not-app.j2"),
    ("sites/{{ empty }}{{ suffix }}/alias/app.j2", "alias/app.j2", "alias/not-app.j2"),
])
def test_dynamic_role_template_keeps_literal_pattern_boundaries(tmp_path, monkeypatch, src, matched, excluded):
    _write(tmp_path, {"pb.yml": """
- hosts: localhost
  gather_facts: false
  roles: [r]
""", "roles/r/tasks/main.yml": """
- set_fact: {name: alias/app, group: alias, staged: false, empty: '', suffix: ''}
- template: {src: "%s", dest: "output.txt"}
""" % src, "roles/r/templates/sites/app.j2": "ordinary\n",
        "shared/app.j2": "linked\n", "shared/other.j2": "excluded\n",
        "shared/not-app.j2": "excluded\n"})
    sites = tmp_path / "roles/r/templates/sites"
    for name in ("alias", "report-alias"):
        (sites / name).symlink_to(tmp_path / "shared", target_is_directory=True)

    linked_stat = (tmp_path / "shared/app.j2").stat()
    reads = []
    original_fdopen = os.fdopen

    def track_linked_read(fd, *args, **kwargs):
        if os.path.samestat(os.fstat(fd), linked_stat):
            reads.append(fd)
        return original_fdopen(fd, *args, **kwargs)

    monkeypatch.setattr(os, "fdopen", track_linked_read)
    source, _manifest = compile_playbook(str(tmp_path / "pb.yml"))
    template = next(node for node in _task_nodes(_bundle_json(source)[0]["tasks"])
                    if node.get("action", "").endswith("template"))
    direct = template["_baked_direct_sources"]
    assert "sites/" + matched in direct
    assert "sites/" + excluded not in direct
    assert "excluded\n" not in template["_baked"].values()
    assert len(reads) == 1


@pytest.mark.parametrize("src", [
    "sites/{% if use_blue %}blue{% elif use_green %}green{% else %}orange{% endif %}/{{ name }}.j2",
    "sites/{{ 'blue' if use_blue else ('green' if use_green else 'orange') }}/{{ name }}.j2",
    "sites/{{ ('blue' if use_blue else ('green' if use_green else 'orange')) ~ '/' ~ name }}.j2",
    "sites/{% if use_blue %}{% set color = 'blue' %}{% elif use_green %}{% set color = 'green' %}"
    "{% else %}{% set color = 'orange' %}{% endif %}{{ color }}/{{ name }}.j2",
])
def test_dynamic_role_template_bakes_only_conditional_directory_choices(tmp_path, src):
    _write(tmp_path, {"pb.yml": """
- hosts: localhost
  gather_facts: false
  roles: [r]
""", "roles/r/tasks/main.yml": """
- set_fact: {name: app, use_blue: false, use_green: true}
- template: {src: "%s", dest: output.txt}
""" % src, "roles/r/templates/sites/local.j2": "ordinary template\n",
        "shared/blue/app.j2": "blue template\n", "shared/green/app.j2": "green template\n",
        "shared/orange/app.j2": "orange template\n", "shared/prod/client-key.j2": "unrelated input\n"})
    sites = tmp_path / "roles/r/templates/sites"
    for name in ("blue", "green", "orange", "prod"):
        (sites / name).symlink_to(tmp_path / "shared" / name, target_is_directory=True)

    playbook = tmp_path / "pb.yml"
    expected = _ansible(playbook, returncode=0)
    destination = tmp_path / "output.txt"
    assert destination.read_text() == "green template\n"
    destination.unlink()
    assert _ansiroll(playbook, tmp_path, returncode=0) == expected
    assert destination.read_text() == "green template\n"
    template = next(node for node in _task_nodes(_bundle_json((tmp_path / "compiled.py").read_text())[0]["tasks"])
                    if node.get("action", "").endswith("template"))
    assert set(template["_baked_direct_sources"]) == {"sites/%s/app.j2" % name for name in ("blue", "green", "orange")}


def test_dynamic_role_template_pattern_handles_many_repeated_literals():
    from ansiroll.loader import _linked_role_source_matches, _linked_role_source_patterns

    _, patterns = _linked_role_source_patterns("sites/" + "{{ name }}a" * 24 + "b{{ name }}.j2")
    (_, pattern), = patterns
    path = "sites/" + "a" * 100
    assert not _linked_role_source_matches(pattern, path + ".j2")
    assert _linked_role_source_matches(pattern, path + "b.j2")


def test_dynamic_role_template_bounds_expansion_of_assigned_path_parts():
    from ansiroll.loader import _linked_role_source_patterns

    setup = "{% set prefix = 'abcdefghijklmnop' %}"
    doubling = "{% set prefix = prefix ~ prefix %}"
    path = "sites/{{ prefix }}-{{ name }}.j2"
    assert _linked_role_source_patterns(setup + doubling * 4 + path) is not None
    assert _linked_role_source_patterns(setup + doubling * 14 + path) is None


def test_complete_statement_source_patterns_keep_existing_role_restriction():
    from ansiroll.loader import _linked_role_source_patterns

    src = "{% if selected %}files/selected.zip{% else %}files/alternate.zip{% endif %}"
    assert _linked_role_source_patterns(src) is None
    _, patterns = _linked_role_source_patterns(src, allow_absolute=True)
    assert [prefix for prefix, _ in patterns] == ["files/selected.zip", "files/alternate.zip"]


def test_literal_loop_archive_patterns_require_exact_output():
    from ansiroll.loader import _linked_role_source_patterns

    assert _linked_role_source_patterns("files/{{ archive_name | lower }}.zip", allow_absolute=True,
                                        literal_loop=("archive_name", ["selected"])) is None
    assert _linked_role_source_patterns("{{ item }}", allow_absolute=True,
                                        literal_loop=("archive_name", ["files/selected.zip"])) is None


def test_literal_loop_archive_patterns_follow_known_conditions():
    from ansiroll.loader import _linked_role_source_patterns

    src = "files/{% if archive_name == 'first' %}{{ archive_name }}-a{% else %}{{ archive_name }}-b{% endif %}.zip"
    _, patterns = _linked_role_source_patterns(src, allow_absolute=True, literal_loop=("archive_name", ["first", "second"]))
    assert [prefix for prefix, _ in patterns] == ["files/first-a.zip", "files/second-b.zip"]


def test_literal_numeric_loop_archive_patterns_keep_scalar_types():
    from ansiroll.loader import _linked_role_source_patterns

    src = ("{% set archive_id = item %}files/"
           "{% if archive_id == 7 %}number{% else %}text{% endif %}-{{ archive_id }}.zip")
    _, patterns = _linked_role_source_patterns(src, allow_absolute=True, literal_loop=("item", [7, "7"]))
    assert [pattern for _, pattern in patterns] == ["files/number-7.zip", "files/text-7.zip"]


def test_live_archive_wildcard_retains_literal_path_spelling():
    from ansiroll.loader import _linked_role_source_matches, _linked_role_source_patterns

    _, ((_, pattern),) = _linked_role_source_patterns("./archives//{{ name }}.zip", allow_absolute=True)
    assert _linked_role_source_matches(pattern, "./archives//fixture.zip")
    assert not _linked_role_source_matches(pattern, "archives/fixture.zip")


@pytest.mark.parametrize("source", [
    "{{ name }}",
    "{{ name | basename }}",
    "archives/{{ name | lower }}.zip",
    "archives/{{ paths.current }}.zip",
    "{% set path = name | lower %}archives/{{ path }}.zip",
])
def test_live_archive_rejects_output_without_known_shape(source):
    from ansiroll.loader import _linked_role_source_patterns

    assert _linked_role_source_patterns(source, allow_absolute=True) is None


def test_literal_archive_loop_preserves_original_indices():
    from ansiroll.loader import _linked_role_source_patterns

    source = "archives/{% if archive_index == 0 %}first{% else %}next{% endif %}-{{ archive_index }}.zip"
    _, patterns = _linked_role_source_patterns(
        source, allow_absolute=True, literal_loop=("item", [{"label": "first"}, "second"]), index_var="archive_index")
    assert [pattern for _, pattern in patterns] == ["archives/first-0.zip", "archives/next-1.zip"]


@pytest.mark.parametrize(("literal_directory", "prefix"), [("", "alias/"), ("alias", "/")])
def test_dynamic_role_template_preserves_directory_before_computed_dot(tmp_path, literal_directory, prefix):
    _write(tmp_path, {"pb.yml": """
- hosts: localhost
  gather_facts: false
  roles: [r]
""", "roles/r/tasks/main.yml": """
- set_fact: {prefix: "%s"}
- template: {src: "sites/%s{{ prefix }}./app.j2", dest: "output.txt"}
""" % (prefix, literal_directory), "roles/r/templates/shared/app.j2": "linked template\n"})
    sites = tmp_path / "roles/r/templates/sites"
    sites.mkdir()
    (sites / "alias").symlink_to("../shared", target_is_directory=True)
    (sites / "other").symlink_to("../shared", target_is_directory=True)

    playbook = tmp_path / "pb.yml"
    expected = _ansible(playbook, returncode=0)
    destination = tmp_path / "output.txt"
    destination.unlink()
    assert _ansiroll(playbook, tmp_path, returncode=0) == expected
    assert destination.read_text() == "linked template\n"
    if literal_directory:
        template = next(node for node in _task_nodes(_bundle_json((tmp_path / "compiled.py").read_text())[0]["tasks"])
                        if node.get("action", "").endswith("template"))
        assert "sites/other/app.j2" not in template["_baked_direct_sources"]


def test_dynamic_role_template_rejects_link_target_replaced_during_open(tmp_path, monkeypatch):
    from ansiroll import loader

    project = tmp_path / "project"
    _write(project, {"pb.yml": """
- hosts: localhost
  gather_facts: false
  roles: [r]
""", "roles/r/tasks/main.yml": """
- set_fact: {selection: alias/app}
- template: {src: "sites/{{ selection }}.j2", dest: "unused"}
""", "roles/r/templates/sites/local.j2": "local\n",
        "shared/app.j2": "allowed\n"})
    _write(tmp_path, {"outside/app.j2": "outside\n"})
    shared = project / "shared"
    (project / "roles/r/templates/sites/alias").symlink_to(shared, target_is_directory=True)

    opened = []
    open_linked_source = loader._open_linked_role_source

    def replace_target(path):
        if path == str(shared / "app.j2") and not opened:
            opened.append(path)
            shared.rename(project / "moved")
            shared.symlink_to(tmp_path / "outside", target_is_directory=True)
        return open_linked_source(path)

    monkeypatch.setattr(loader, "_open_linked_role_source", replace_target)
    source, _manifest = compile_playbook(str(project / "pb.yml"))
    template = next(node for node in _task_nodes(_bundle_json(source)[0]["tasks"])
                    if node.get("action", "").endswith("template"))
    assert opened == [str(shared / "app.j2")]
    assert set(template["_baked"]) == {"sites/local.j2"}


@pytest.mark.parametrize("src", [
    "sites/.private/{{ selection }}.j2",
    "sites/{{ selection }}{% if staged %}.staging{% else %}.j2{% endif %}",
    "sites/{{ selection }}.j2/",
    "sites/{{ selection }}.j2/.",
])
def test_dynamic_role_template_skips_excluded_or_unusable_linked_candidates(tmp_path, src):
    _write(tmp_path, {"pb.yml": """
- hosts: localhost
  gather_facts: false
  roles: [r]
""", "roles/r/tasks/main.yml": """
- set_fact: {selection: alias/app, staged: false}
- template: {src: "%s", dest: "unused"}
""" % src, "roles/r/templates/sites/local.j2": "ordinary\n",
        "shared/alias/app.j2": "linked\n",
        "links/app.j2": "nested linked\n",
        "links/unrelated.txt": "never bundle this\n"})
    sites = tmp_path / "roles/r/templates/sites"
    (sites / ".private").symlink_to(tmp_path / "shared", target_is_directory=True)
    (sites / "alias").symlink_to(tmp_path / "links", target_is_directory=True)
    (tmp_path / "shared/alias/nested").symlink_to(tmp_path / "links", target_is_directory=True)

    source, _manifest = compile_playbook(str(tmp_path / "pb.yml"))
    template = next(node for node in _task_nodes(_bundle_json(source)[0]["tasks"])
                    if node.get("action", "").endswith("template"))
    assert "_baked_direct_sources" not in template


def test_dynamic_role_template_keeps_ordinary_sources_at_link_limit(tmp_path):
    _write(tmp_path, {"pb.yml": """
- hosts: localhost
  gather_facts: false
  roles: [r]
""", "roles/r/tasks/main.yml": """
- set_fact: {selection: local}
- template: {src: "sites/{{ selection }}.j2", dest: "unused"}
""", "roles/r/templates/sites/local.j2": "ordinary\n",
        "shared/unrelated.txt": "unrelated\n"})
    sites = tmp_path / "roles/r/templates/sites"
    for index in range(4097):
        (sites / str(index)).symlink_to(tmp_path / "shared", target_is_directory=True)

    source, _manifest = compile_playbook(str(tmp_path / "pb.yml"))
    template = next(node for node in _task_nodes(_bundle_json(source)[0]["tasks"])
                    if node.get("action", "").endswith("template"))
    assert "sites/local.j2" in template["_baked"]
    assert "_baked_direct_sources" not in template


def test_dynamic_role_template_counts_duplicate_search_roots_once(tmp_path):
    _write(tmp_path, {"pb.yml": """
- hosts: localhost
  gather_facts: false
  roles: [r]
""", "roles/r/tasks/main.yml": "- include_tasks: sub/entry.yml\n",
        "roles/r/tasks/sub/entry.yml": """
- set_fact: {selection: alias/app}
- template: {src: "sites/{{ selection }}.j2", dest: output.txt}
""", "roles/r/templates/sites/local.txt": "unrelated\n",
        "unused/data.txt": "unrelated alias target\n", "shared/app.j2": "playbook template\n"})
    sites = tmp_path / "roles/r/templates/sites"
    for index in range(2048):
        (sites / str(index)).symlink_to(tmp_path / "unused", target_is_directory=True)
    later = tmp_path / "templates/sites"
    later.mkdir(parents=True)
    (later / "alias").symlink_to(tmp_path / "shared", target_is_directory=True)

    playbook = tmp_path / "pb.yml"
    expected = _ansible(playbook, returncode=0)
    destination = tmp_path / "output.txt"
    assert destination.read_text() == "playbook template\n"
    destination.unlink()
    assert _ansiroll(playbook, tmp_path, returncode=0) == expected
    assert destination.read_text() == "playbook template\n"


def test_compiles_are_identical_across_hash_seeds_and_cwds(tmp_path):
    _write(tmp_path, {"pb.yml": """
- hosts: localhost
  gather_facts: false
  vars: {a: 1, b: 2, c: 3}
  roles: [r]
""", "roles/r/tasks/main.yml": """
- template: src="{{ item }}" dest=/tmp/never
  loop: "{{ things | default([]) }}"
- include_tasks: t.yml
""", "roles/r/tasks/t.yml": "- debug: msg=x\n",
        "roles/r/templates/b.j2": "b\n", "roles/r/templates/a.j2": "a\n"})
    outputs = []
    for seed, cwd in (("1", ROOT), ("2", str(tmp_path))):
        out = tmp_path / ("o%s.py" % seed)
        env = _env()
        env["PYTHONHASHSEED"] = seed
        subprocess.check_call(
            [sys.executable, "-m", "ansiroll.cli", "compile", str(tmp_path / "pb.yml"),
             "-o", str(out)], cwd=cwd, env=env,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        outputs.append(out.read_bytes())
    assert outputs[0] == outputs[1]


def test_freeze_follows_vars_lookups_to_runtime_values(tmp_path):
    _write(tmp_path, {"pb.yml": """
- hosts: localhost
  gather_facts: false
  vars:
    home: "{{ '~' | expanduser }}"
    alias: "{{ lookup('vars', 'home') }}"
  tasks:
    - debug: msg="{{ alias }}"
"""})
    playbook = tmp_path / "pb.yml"
    _source, manifest = compile_playbook(str(playbook), freeze_playbook_vars=True)
    assert "alias" not in manifest["tree_shake"]["frozen_var_names"]
    with pytest.raises(ValueError):
        compile_playbook(str(playbook), freeze_vars=["alias"])


def test_tree_shake_keeps_conditions_reading_loop_bindings_through_aliases(tmp_path):
    _write(tmp_path, {"pb.yml": """
- hosts: localhost
  gather_facts: false
  tasks:
    - debug: msg=ALIAS
      loop: [dev]
      loop_control: {loop_var: env}
      when: alias == 'dev'
"""})
    playbook = tmp_path / "pb.yml"
    extra = {"env": "prod", "alias": "{{ env | default('prod') }}"}
    expected = _ansible(playbook, "-e", json.dumps(extra))
    assert expected[0] == ["ALIAS"]
    _source, manifest = compile_playbook(str(playbook), extra_vars=extra, tree_shake=True)
    assert manifest["tree_shake"]["removed_nodes"] == 0
    assert _ansiroll(playbook, tmp_path, "--tree-shake", "-e", json.dumps(extra)) == expected


def test_vars_files_parse_error_does_not_try_next_candidate(tmp_path):
    _write(tmp_path, {"pb.yml": """
- hosts: localhost
  gather_facts: false
  vars_files:
    - [broken.yml, fallback.yml]
  tasks:
    - debug: msg=RAN
""", "broken.yml": "key: [unclosed\n", "fallback.yml": "key: value\n",
        "vars/broken.yml": "key: [unclosed\n", "vars/fallback.yml": "key: value\n"})
    from ansible.errors import AnsibleParserError

    with pytest.raises(AnsibleParserError):
        compile_playbook(str(tmp_path / "pb.yml"))


def test_include_filename_merges_role_defaults_and_play_vars(tmp_path, monkeypatch):
    from ansible import constants as C

    monkeypatch.setattr(C, "DEFAULT_HASH_BEHAVIOUR", "merge")
    monkeypatch.setenv("ANSIBLE_HASH_BEHAVIOUR", "merge")
    _write(tmp_path, {"pb.yml": """
- hosts: localhost
  gather_facts: false
  vars:
    selection: {other: value}
  roles: [r]
""", "roles/r/defaults/main.yml": "selection: {part: left}\n",
        "roles/r/tasks/main.yml": '- include_tasks: "{{ selection.part }}.yml"\n',
        "roles/r/tasks/left.yml": "- debug: msg=MERGED\n"})
    playbook = tmp_path / "pb.yml"
    expected = _ansible(playbook)
    assert expected[0] == ["MERGED"]
    assert compile_playbook(str(playbook))[1]["fallback_tasks"] == []
    assert _ansiroll(playbook, tmp_path) == expected


def test_vars_files_name_from_extra_vars_selects_include(tmp_path):
    _write(tmp_path, {"pb.yml": """
- hosts: localhost
  gather_facts: false
  vars:
    selected: old.yml
  vars_files:
    - "{{ config_file }}"
  tasks:
    - include_tasks: "{{ selected }}"
""", "selection.yml": "selected: new.yml\n", "vars/selection.yml": "selected: new.yml\n",
        "old.yml": "- debug: msg=OLD\n", "new.yml": "- debug: msg=NEW\n"})
    playbook = tmp_path / "pb.yml"
    args = ("-e", "config_file=selection.yml")
    expected = _ansible(playbook, *args)
    assert expected[0] == ["NEW"]
    assert _ansiroll(playbook, tmp_path, *args) == expected


def test_unresolved_vars_files_name_leaves_templated_include_to_runtime(tmp_path):
    _write(tmp_path, {"pb.yml": """
- hosts: localhost
  vars:
    selected: old.yml
  vars_files:
    - "{{ ansible_system | lower }}.yml"
  tasks:
    - name: Select task file
      include_tasks: "{{ selected }}"
""", "old.yml": "- debug: msg=OLD\n"})
    _source, manifest = compile_playbook(str(tmp_path / "pb.yml"))
    assert [item["name"] for item in manifest["fallback_tasks"]] == ["Select task file"]


def test_unresolved_vars_files_name_keeps_includes_named_by_extra_vars_or_literals(tmp_path):
    _write(tmp_path, {"pb.yml": """
- hosts: localhost
  gather_facts: false
  vars_files:
    - "{{ ansible_system | lower }}.yml"
  tasks:
    - name: From extra vars
      include_tasks: "{{ flavor }}.yml"
    - name: From a literal
      include_tasks: "{{ 'x' }}.yml"
""", "x.yml": "- debug: msg=X\n"})
    _source, manifest = compile_playbook(str(tmp_path / "pb.yml"), extra_vars={"flavor": "x"})
    assert manifest["fallback_tasks"] == []


_CORE = tuple(int(part) for part in ANSIBLE_VERSION.split(".")[:2])


def _run_both(playbook, tmp_path, *compile_args):
    """Return (returncode, output) of ansible-playbook and of the compiled script, for runs that may abort."""
    ansible = subprocess.run(
        [os.path.join(os.path.dirname(sys.executable), "ansible-playbook"), "-i", "localhost,", "-c", "local",
         "-e", "ansible_python_interpreter=" + sys.executable, str(playbook)],
        cwd=str(playbook.parent), env=_env(), capture_output=True, text=True)
    out = tmp_path / "compiled.py"
    proc = subprocess.run([sys.executable, "-m", "ansiroll.cli", "compile", str(playbook), "-o", str(out)]
                          + list(compile_args), cwd=ROOT, env=_env(), capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr
    run = subprocess.run([sys.executable, str(out)], cwd=str(playbook.parent), env=_env(),
                         capture_output=True, text=True)
    return ((ansible.returncode, ansible.stdout + ansible.stderr), (run.returncode, run.stdout + run.stderr))


@pytest.mark.parametrize("name, gather, aborts", [
    ("vars/{{ nope_undefined }}.yml", "true", True),
    ("vars/{{ nope_undefined }}.yml", "false", False),
    ("vars/{{ ansible_nope | default('a') + 1 }}.yml", "false", True),
    # Before 2.15 get_vars defaulted to include_delegate_to=True, which makes a missing vars file fatal.
    ("vars/{{ ansible_system | lower }}-missing.yml", "true", _CORE < (2, 15)),
])
def test_deferred_vars_files_abort_like_ansible(tmp_path, name, gather, aborts):
    _write(tmp_path, {"pb.yml": """
- hosts: localhost
  gather_facts: %s
  vars_files:
    - "%s"
  tasks:
    - debug: msg=reached
""" % (gather, name), "vars/other.yml": "x: 1\n"})
    (ansible_rc, ansible_out), (rc, out) = _run_both(tmp_path / "pb.yml", tmp_path)
    assert (ansible_rc != 0, "reached" not in ansible_out) == (aborts, aborts), ansible_out
    assert (rc != 0, "reached" not in out) == (aborts, aborts), out
    assert "Traceback" not in out


def test_selected_deferred_vars_file_that_fails_to_parse_aborts(tmp_path):
    _write(tmp_path, {"pb.yml": """
- hosts: localhost
  vars_files:
    - ["vars/{{ ansible_system | lower }}.yml", "vars/default.yml"]
  tasks:
    - debug: msg=reached
""", "vars/linux.yml": "a: [1\n", "vars/darwin.yml": "a: [1\n", "vars/default.yml": "x: 1\n"})
    (ansible_rc, ansible_out), (rc, out) = _run_both(tmp_path / "pb.yml", tmp_path)
    assert ansible_rc == 4 and "reached" not in ansible_out
    assert rc == 4 and "reached" not in out, out


def test_freezing_skips_names_set_by_deferred_vars_files(tmp_path):
    _write(tmp_path, {"pb.yml": """
- hosts: localhost
  vars:
    os_name: generic
  vars_files:
    - "vars/{{ ansible_system | lower }}.yml"
  tasks:
    - debug: msg="{{ os_name }}"
""", "vars/linux.yml": "os_name: linux\n", "vars/darwin.yml": "os_name: darwin\n"})
    playbook = tmp_path / "pb.yml"
    _source, manifest = compile_playbook(str(playbook), freeze_playbook_vars=True)
    assert "os_name" not in manifest["tree_shake"]["frozen_var_names"]
    with pytest.raises(ValueError, match="shadows it"):
        compile_playbook(str(playbook), freeze_vars=["os_name"])
    expected = _ansible(playbook)
    assert expected[0] == ["linux"]
    assert _ansiroll(playbook, tmp_path, "--freeze-playbook-vars") == expected


def test_deferred_vars_files_bundle_valid_vars_but_keep_vault_data_out(tmp_path):
    from ansible.parsing.vault import VaultLib, VaultSecret
    from ansiroll.loader import parse_playbook

    secret = VaultLib([("default", VaultSecret(b"pw"))]).encrypt("token: hunter2\n")
    _write(tmp_path, {"pb.yml": """
- hosts: localhost
  vars_files:
    - "{{ ansible_system | lower }}.yml"
  tasks:
    - debug: msg=reached
""", "list.yml": "- x: 0\n- x: 1\n", "invalid.yml": "- x: 1\n- scalar\n", "plain.yml": "x: 1\n", "pw.txt": "pw\n"})
    (tmp_path / "vault.yml").write_bytes(secret)
    inline = VaultLib([("default", VaultSecret(b"pw"))]).encrypt("hunter3").decode()
    (tmp_path / "inline.yml").write_text("token: !vault |\n" + "".join("  %s\n" % line for line in inline.splitlines()))
    plays, _actions = parse_playbook(str(tmp_path / "pb.yml"), vault_password_file=str(tmp_path / "pw.txt"))
    files = {os.path.basename(path): data for path, data in plays[0]["deferred_vars_files"][0]["files"].items()}
    assert files["plain.yml"] == [{"x": 1}]
    assert files["list.yml"] == [{"x": 0}, {"x": 1}]
    assert "__ansiroll_vars_file_error__" in files["invalid.yml"]
    for name in ("vault.yml", "inline.yml"):
        assert set(files[name]) == {"__ansiroll_vars_file_error__"}, name
    assert "hunter2" not in json.dumps(files) and "hunter3" not in json.dumps(files)


def test_deferred_vars_files_name_with_leading_template_fails_to_compile(tmp_path):
    _write(tmp_path, {"pb.yml": """
- hosts: localhost
  vars_files:
    - "{{ ansible_env.HOME }}/vars.yml"
  tasks:
    - debug: msg=reached
"""})
    with pytest.raises(ValueError, match="starts with a template"):
        compile_playbook(str(tmp_path / "pb.yml"))
