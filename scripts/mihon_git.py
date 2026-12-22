"""Prepare a scoped source commit and validate its Git tree before publishing."""
import os
import re
import subprocess
import tempfile
from pathlib import Path

from mihon_modules import MODULE, dependencies, module_roots, records

REPOSITORY = "code-by-alef/extensoes_mihon"
GITHUB_URL = f"https://github.com/{REPOSITORY}"
RAW_URL = f"https://raw.githubusercontent.com/{REPOSITORY}/repo"
ASSETS_URL = f"{GITHUB_URL}/raw/repo"
LIST = "personal-extensions.txt"
INPUT = re.compile(r"(?:build\.gradle\.kts|src/.+\.(?:kt|java|aidl|proto)|res/.+\.(?:png|xml|webp|jpg|jpeg|json|ttf|otf)|"
                   r"assets/.+\.(?:js|css|json|html|txt|bin|wasm|png)|AndroidManifest\.xml|(?:consumer-rules|proguard-rules)\.pro)")


def git(root, *args, env=None, data=None):
    result = subprocess.run(["git", *args], cwd=root, env=env, input=data, capture_output=True, timeout=120)
    if result.returncode:
        raise ValueError(result.stderr.decode("utf-8", "replace").strip() or f"Falha no Git ({args[0]})")
    return result.stdout.decode("utf-8").rstrip("\r\n")


def paths(root, *args):
    return set(filter(None, git(root, *args).split("\0")))


def verify_tree(root, tree):
    active = list(records(git(root, "show", f"{tree}:{LIST}")))
    if len(active) != len(set(active)) or any(not MODULE.fullmatch(m) for m in active):
        raise ValueError("Lista com caminho inválido ou duplicado no commit.")
    todo = set(active)
    checked = set()
    while todo:
        module = todo.pop()
        if module in checked:
            continue
        checked.add(module)
        entries = paths(root, "ls-tree", "-r", "--name-only", "-z", tree, "--", module)
        build = module + "/build.gradle.kts"
        if build not in entries:
            raise ValueError(f"Módulo ausente no commit: {module}")
        if module in active and not any(p.startswith(module + "/src/") and p.endswith((".java", ".kt")) for p in entries):
            raise ValueError(f"Código-fonte ausente no commit: {module}")
        todo.update(dependencies(git(root, "show", tree + ":" + build)) - checked)


def prepare(root, modules):
    modules = set(modules)
    if not modules or not all(MODULE.fullmatch(m) for m in modules):
        raise ValueError("Seleção de módulos inválida.")
    if git(root, "branch", "--show-current") != "main":
        raise ValueError("Selecione main antes de publicar.")
    base = git(root, "rev-parse", "HEAD")
    entry = git(root, "show", f"{base}:{LIST}")
    selected = set()
    for module in modules:
        for part in module_roots(root, module):
            tracked = paths(root, "ls-files", "-z", "--", part)
            new = paths(root, "ls-files", "--others", "--exclude-standard", "-z", "--", part)
            inputs = {p for p in tracked | new if INPUT.fullmatch(p[len(part)+1:])}
            # Ignored build output is irrelevant, but an ignored source or resource is a broken checkout.
            for sub in ("src", "res", "assets"):
                folder = root / part / sub
                if folder.is_dir():
                    for file in folder.rglob("*"):
                        relative = file.relative_to(root).as_posix()
                        if file.is_file() and relative not in inputs and INPUT.fullmatch(relative[len(part)+1:]):
                            raise ValueError(f"Arquivo necessário ignorado pelo Git: {relative}")
            if part != module and git(root, "ls-tree", base, "--", part):
                if git(root, "status", "--porcelain", "--", part):
                    raise ValueError(f"Dependência compartilhada alterada: revise e confirme {part} antes do envio.")
                continue
            for p in inputs:
                file = root / p
                if file.is_symlink() or (p in new and file.suffix.lower() in (".jks", ".keystore", ".apk", ".tmp", ".bak", ".pem", ".key")):
                    raise ValueError(f"Arquivo inesperado no módulo: {p}")
            selected.update(inputs)

    additions = modules - set(records(entry))
    staged = paths(root, "diff", "--cached", "--name-only", "-z")
    if staged & (selected | ({LIST} if additions else set())):
        raise ValueError("Existem alterações preparadas nos arquivos da publicação. Revise o índice antes de continuar.")
    with tempfile.TemporaryDirectory() as folder:
        env = {**os.environ, "GIT_INDEX_FILE": str(Path(folder) / "index")}
        git(root, "read-tree", base, env=env)
        if selected:
            git(root, "add", "-A", "--", *sorted(selected), env=env)
        if additions:
            data = (entry.rstrip() + "\n" + "\n".join(sorted(additions)) + "\n").lstrip("\n")
            blob = git(root, "hash-object", "-w", "--stdin", data=data.encode())
            git(root, "update-index", "--add", "--cacheinfo", f"100644,{blob},{LIST}", env=env)
        tree = git(root, "write-tree", env=env)
        verify_tree(root, tree)
        if git(root, "rev-parse", "HEAD^{tree}") == tree:
            return base
        sha = git(root, "commit-tree", tree, "-p", base, "-m", "Publica fontes Mihon selecionadas")
        git(root, "update-ref", "-m", "Publica fontes Mihon selecionadas", "refs/heads/main", sha, base)
        # Synchronize only our paths, keeping other staged and working changes intact.
        git(root, "restore", "--staged", "--source=" + sha, "--", *sorted(selected | ({LIST} if additions else set())))
        return sha


def destination(root):
    remote = git(root, "remote", "get-url", "--push", "--all", "origin")
    if remote.removesuffix(".git") not in ("https://github.com/" + REPOSITORY, "git@github.com:" + REPOSITORY):
        raise ValueError("O destino de publicação não corresponde ao repositório Mihon.")
