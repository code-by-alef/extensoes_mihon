"""Publish TsukiMix-compatible extensions to the personal Usagi repository."""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
import uuid
import zipfile
from pathlib import Path
from urllib.request import Request, urlopen

from auto_add_site import ROOT
from usagi_extensions import MAX_UPLOAD, OUTPUT, inspect_apk

REPOSITORY = "code-by-alef/extensoes_usagi"
GITHUB_URL = f"https://github.com/{REPOSITORY}"
RAW_URL = f"https://raw.githubusercontent.com/{REPOSITORY}/main"
CATALOG_URL = f"{RAW_URL}/index.json"
SETTINGS = OUTPUT / "publication-settings.json"
PACKAGE = re.compile(r"[a-zA-Z_][a-zA-Z0-9_]*(?:\.[a-zA-Z_][a-zA-Z0-9_]*)+")
CONTENT_WARNINGS = {
    0: "CONTENT_WARNING_UNSPECIFIED", 1: "CONTENT_WARNING_SAFE",
    2: "CONTENT_WARNING_MIXED", 3: "CONTENT_WARNING_NSFW",
}
README = f"""# Minhas Extensões — Usagi

Catálogo pessoal de extensões compatíveis com o TsukiMix do Usagi 1.2.

## Instalação e atualização

No Usagi, abra **Gerenciar plugins**, escolha a importação por URL e cole o
endereço abaixo. Abra o catálogo do repositório e instale a extensão que deseja.
Para atualizar, recarregue o catálogo e instale a versão oferecida pelo aplicativo.

`{CATALOG_URL}`

Também é possível baixar um JAR individual e importá-lo como arquivo local em
**Gerenciar plugins**.
Cada JAR contém o APK original com o manifesto Android, DEX e recursos usados
pelo TsukiMix. Consulte `SHA256SUMS` para verificar a integridade dos JARs e
`ATTRIBUTION.md` para consultar os respectivos códigos-fonte e licenças.
"""


def read_json(path: Path, default):
    if not path.exists():
        return default
    return json.loads(path.read_text(encoding="utf-8"))


def write_text(path: Path, value: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", newline="\n", dir=path.parent, delete=False,
    ) as file:
        temporary = Path(file.name)
        file.write(value)
    try:
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def write_json(path: Path, value) -> None:
    write_text(path, json.dumps(value, ensure_ascii=False, indent=2) + "\n")


def automatic() -> bool:
    return read_json(SETTINGS, {}).get("automatic") is True


def set_automatic(enabled: bool) -> None:
    write_json(SETTINGS, {"automatic": enabled})


def command(*args: str, cwd: Path | None = None) -> str:
    env = {**os.environ, "GH_PROMPT_DISABLED": "1", "GIT_TERMINAL_PROMPT": "0"}
    result = subprocess.run(
        args, cwd=cwd, env=env, capture_output=True, encoding="utf-8", errors="replace", timeout=75,
    )
    if result.returncode:
        raise ValueError(result.stderr.strip() or f"{args[0]} terminou com código {result.returncode}.")
    return result.stdout.strip()


def github_user() -> dict:
    return json.loads(command("gh", "api", "user", "--jq", "{login, id}"))


def check_destination() -> dict:
    repo = json.loads(command(
        "gh", "api", f"repos/{REPOSITORY}",
        "--jq", "{full_name, default_branch, private, push: .permissions.push, size}",
    ))
    if repo["full_name"] != REPOSITORY or repo["private"] or repo["default_branch"] != "main":
        raise ValueError("O destino precisa ser o repositório público do Usagi na branch main.")
    if not repo["push"]:
        raise ValueError(f"A conta GitHub precisa de permissão Write (Contents: read/write) em {REPOSITORY}.")
    return repo


def fetch(url: str) -> bytes:
    request = Request(url, headers={"User-Agent": "Minhas-Extensoes-Usagi", "Cache-Control": "no-cache"})
    with urlopen(request, timeout=12) as response:
        return response.read(MAX_UPLOAD + 1)


def published_catalog() -> list[dict]:
    catalog = json.loads(fetch(CATALOG_URL))
    return catalog["extensionList"]["extensions"]


def jar_identifier(path: Path) -> str:
    return path.resolve().relative_to(OUTPUT.resolve()).as_posix()


def local_jar(identifier: str) -> Path:
    path = (OUTPUT / identifier).resolve()
    if not path.is_relative_to(OUTPUT.resolve()) or path.suffix.lower() != ".jar" or not path.is_file():
        raise ValueError("Selecione um JAR válido da lista local.")
    return path


def local_artifacts() -> list[dict]:
    results = []
    for path in sorted(OUTPUT.glob("*/*.jar"), key=lambda p: p.stat().st_mtime, reverse=True):
        if not path.resolve().is_relative_to(OUTPUT.resolve()):
            continue
        state = read_json(path.with_suffix(".publication.json"), {})
        source = read_json(path.with_suffix(".source.json"), {})
        results.append({"id": jar_identifier(path), "name": path.name, "version": source.get("versionName"), **state})
    return results


def publication_status() -> dict:
    result = {
        "repository": GITHUB_URL, "catalog": CATALOG_URL, "automatic": automatic(),
        "local": local_artifacts(), "published": [],
    }
    try:
        result["account"] = github_user()["login"]
        check_destination()
        result["canPublish"] = True
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        result["authError"] = str(error)
    try:
        result["published"] = published_catalog()
    except (OSError, ValueError, KeyError) as error:
        result["catalogError"] = str(error)
    return result


def read_payload(jar: Path) -> bytes:
    if jar.stat().st_size > MAX_UPLOAD:
        raise ValueError("O JAR excede o tamanho permitido.")
    with zipfile.ZipFile(jar) as archive:
        members = [entry for entry in archive.infolist() if not entry.is_dir() and entry.filename.lower().endswith(".apk")]
        if len(members) != 1 or members[0].file_size > MAX_UPLOAD:
            raise ValueError("O JAR precisa conter um único APK Android com DEX.")
        return archive.read(members[0])


def matching_source_info(jar: Path, apk: bytes, package: str, code: int) -> dict:
    checksum = hashlib.sha256(apk).hexdigest()
    info = read_json(jar.with_suffix(".source.json"), {})
    if info.get("apkSha256") == checksum and info.get("packageName") == package and info.get("versionCode") == code:
        return info

    for info_file in (ROOT / "src").glob("*/*/build/keiyoushi-source-info.json"):
        info = read_json(info_file, {})
        if info.get("packageName") != package or info.get("versionCode") != code:
            continue
        for built_apk in (info_file.parent / "outputs/apk/release").glob("*.apk"):
            if hashlib.sha256(built_apk.read_bytes()).hexdigest() == checksum:
                return {**info, "sourcePath": info_file.parent.parent.relative_to(ROOT).as_posix()}
    raise ValueError(
        "JAR preservado. A publicação exige os IDs de fonte e a atribuição do módulo correspondente. "
        "Mantenha o arquivo .source.json junto do JAR ou disponibilize o APK compilado idêntico no projeto."
    )


def artifact_metadata(jar: Path) -> tuple[dict, bytes, str, str]:
    apk = read_payload(jar)
    with tempfile.TemporaryDirectory(prefix="usagi-apk-") as directory:
        path = Path(directory) / "extension.apk"
        path.write_bytes(apk)
        meta = inspect_apk(path)
    package, code = meta["package"], int(meta["versionCode"])
    if not PACKAGE.fullmatch(package) or code <= 0:
        raise ValueError("Pacote ou versão inválidos.")
    info = matching_source_info(jar, apk, package, code)
    sources = [
        {"id": int(item["id"]), "name": item["name"], "language": item["lang"], "homeUrl": item["baseUrl"]}
        for item in info["sources"]
    ]
    if not sources or len({item["id"] for item in sources}) != len(sources):
        raise ValueError("Os metadados precisam declarar IDs de fonte distintos.")
    if not meta.get("iconPath"):
        raise ValueError("O APK não contém o ícone da extensão esperado no catálogo.")
    with zipfile.ZipFile(io.BytesIO(apk)) as archive:
        icon = archive.read(meta["iconPath"])
    if not icon.startswith(b"\x89PNG\x0d\x0a\x1a\x0a"):
        raise ValueError("O ícone Android precisa estar em PNG.")
    source_path = info["sourcePath"]
    if not re.fullmatch(r"src/[a-zA-Z0-9_-]+/[a-zA-Z0-9_-]+", source_path):
        raise ValueError("O caminho de atribuição do módulo é inválido.")
    filename = f"{package}-{code}.jar"
    entry = {
        "name": info["name"], "packageName": package,
        "resources": {"jarUrl": f"{RAW_URL}/jar/{filename}", "iconUrl": f"{RAW_URL}/icon/{package}.png"},
        "extensionLib": meta["extensionLib"], "versionCode": code, "versionName": meta["versionName"],
        "contentWarning": CONTENT_WARNINGS[info["contentWarning"]], "sources": sources,
    }
    return entry, icon, source_path, hashlib.sha256(apk).hexdigest()


def merge_entry(catalog: dict, new: dict) -> dict:
    entries = catalog.setdefault("extensionList", {}).setdefault("extensions", [])
    matching = [entry for entry in entries if entry["packageName"] == new["packageName"]]
    if len(matching) > 1:
        raise ValueError("O catálogo já tem pacotes duplicados. Corrija a entrada antes de atualizar.")
    if matching:
        previous = matching[0]
        if int(previous["versionCode"]) > new["versionCode"]:
            raise ValueError("Já existe uma versão mais recente no catálogo.")
    other_ids = {
        int(item["id"]) for entry in entries if entry["packageName"] != new["packageName"]
        for item in entry.get("sources", [])
    }
    if other_ids.intersection(int(item["id"]) for item in new["sources"]):
        raise ValueError("Outro pacote já usa um dos IDs de fonte.")
    catalog["extensionList"]["extensions"] = sorted(
        [entry for entry in entries if entry["packageName"] != new["packageName"]] + [new],
        key=lambda entry: entry["packageName"],
    )
    return catalog


def update_checkout(checkout: Path, jar: Path, entry: dict, icon: bytes, source: str, payload_hash: str) -> str:
    package = entry["packageName"]
    relative_jar = f"jar/{package}-{entry['versionCode']}.jar"
    paths = ["index.json", "SHA256SUMS", "README.md", "ATTRIBUTION.md", "LICENSE", relative_jar, f"icon/{package}.png"]
    for name in paths:
        path = checkout / name
        if not path.resolve().is_relative_to(checkout.resolve()) or path.is_symlink() or path.parent.is_symlink():
            raise ValueError("Caminho inesperado na cópia do repositório Usagi.")

    target = checkout / relative_jar
    catalog_file = checkout / "index.json"
    catalog = merge_entry(read_json(catalog_file, {"name": "Minhas Extensões — Usagi"}), entry)
    if target.exists():
        if hashlib.sha256(read_payload(target)).hexdigest() != payload_hash:
            raise ValueError("Esta versão já foi publicada com outro conteúdo. Incremente o versionCode.")
    else:
        target.parent.mkdir(exist_ok=True)
        shutil.copyfile(jar, target)
    icon_file = checkout / f"icon/{package}.png"
    icon_file.parent.mkdir(exist_ok=True)
    icon_file.write_bytes(icon)
    write_json(catalog_file, catalog)

    digest = hashlib.sha256(target.read_bytes()).hexdigest()
    checksum_file = checkout / "SHA256SUMS"
    lines = checksum_file.read_text(encoding="utf-8").splitlines() if checksum_file.exists() else []
    lines = [line for line in lines if not line.endswith(f"  {relative_jar}")]
    write_text(checksum_file, "\n".join(sorted([*lines, f"{digest}  {relative_jar}"])) + "\n")
    if not (checkout / "README.md").exists():
        write_text(checkout / "README.md", README)
    if not (checkout / "LICENSE").exists():
        shutil.copyfile(ROOT / "LICENSE", checkout / "LICENSE")
    attribution = checkout / "ATTRIBUTION.md"
    old = attribution.read_text(encoding="utf-8") if attribution.exists() else "# Atribuições\n\n"
    note = (
        f"- `{package}` — [código do módulo](https://github.com/code-by-alef/extensoes_mihon/tree/main/{source}), "
        "baseada no projeto [Keiyoushi](https://github.com/keiyoushi/extensions-source), "
        "licença Apache 2.0. O APK é distribuído dentro de um JAR para o TsukiMix.\n"
    )
    if note not in old:
        write_text(attribution, old.rstrip() + "\n\n" + note)
    command("git", "add", "--", *paths, cwd=checkout)
    return digest


def verify_publication(entry: dict, digest: str) -> None:
    url = entry["resources"]["jarUrl"]
    relative = url.removeprefix(RAW_URL + "/")
    last_error = ""
    for attempt in range(5):
        try:
            if entry not in published_catalog():
                raise ValueError("O catálogo público ainda não mostra a versão publicada.")
            if hashlib.sha256(fetch(url)).hexdigest() != digest:
                raise ValueError("O JAR publicado não corresponde ao SHA-256 esperado.")
            if f"{digest}  {relative}" not in fetch(f"{RAW_URL}/SHA256SUMS").decode().splitlines():
                raise ValueError("O manifesto público ainda não mostra o SHA-256 esperado.")
            if not fetch(entry["resources"]["iconUrl"]).startswith(b"\x89PNG\x0d\x0a\x1a\x0a"):
                raise ValueError("O ícone público não é um PNG válido.")
            return
        except (OSError, ValueError, KeyError) as error:
            last_error = str(error)
            if attempt < 4:
                time.sleep(2)
    raise ValueError(last_error)


def resume_catalog(jar: Path) -> dict:
    state_file = jar.with_suffix(".publication.json")
    state = read_json(state_file, {})
    if not state.get("published") or not state.get("sha256"):
        raise ValueError("O registro de publicação anterior não está disponível.")
    expected_payload = state.get("payloadHash")
    same_file = hashlib.sha256(jar.read_bytes()).hexdigest() == state["sha256"]
    if not same_file and (not expected_payload or hashlib.sha256(read_payload(jar)).hexdigest() != expected_payload):
        raise ValueError("O conteúdo do JAR mudou desde a publicação.")
    try:
        entry = next((row for row in published_catalog() if row["resources"]["jarUrl"] == state["url"]), None)
        if entry is None:
            entry, _, _, _ = artifact_metadata(jar)
        verify_publication(entry, state["sha256"])
    except (OSError, ValueError, KeyError) as error:
        state.update(available=False, error=str(error))
    else:
        state.pop("error", None)
        state.update(available=True, catalogUpdated=True)
    write_json(state_file, state)
    return state


def publish(jar: Path, log=print) -> dict:
    state_file = jar.with_suffix(".publication.json")
    previous = read_json(state_file, {})
    state = {key: value for key, value in previous.items() if key != "error"}
    try:
        entry, icon, source, payload_hash = artifact_metadata(jar)
        if state.get("payloadHash") != payload_hash:
            state.clear()
        state.update(
            validated=True, package=entry["packageName"], version=entry["versionName"],
            versionCode=entry["versionCode"], payloadHash=payload_hash,
        )
        log(f"JAR validado: {entry['name']} {entry['versionName']}")
        check_destination()
        user = github_user()
        git_auth = ("git", "-c", "credential.helper=", "-c", "credential.helper=!gh auth git-credential")
        with tempfile.TemporaryDirectory(prefix="usagi-publish-", ignore_cleanup_errors=True) as directory:
            checkout = Path(directory) / "checkout"
            command(*git_auth, "clone", "--no-tags", f"{GITHUB_URL}.git", str(checkout))
            if command("git", "branch", "--show-current", cwd=checkout) != "main":
                if command("git", "branch", "--all", cwd=checkout):
                    raise ValueError("A cópia do repositório Usagi não está na branch main.")
                command("git", "symbolic-ref", "HEAD", "refs/heads/main", cwd=checkout)
            digest = update_checkout(checkout, jar, entry, icon, source, payload_hash)
            if command("git", "diff", "--cached", "--name-only", cwd=checkout):
                email = f"{user['id']}+{user['login']}@users.noreply.github.com"
                command("git", "-c", f"user.name={user['login']}", "-c", f"user.email={email}",
                        "commit", "-m", f"Publica {entry['name']} {entry['versionName']} para Usagi", cwd=checkout)
                command(*git_auth, "push", f"{GITHUB_URL}.git", "HEAD:refs/heads/main", cwd=checkout)
            state.update(published=True, catalogUpdated=True, available=False,
                         url=entry["resources"]["jarUrl"], sha256=digest)
            write_json(state_file, state)
        log("Publicação concluída e catálogo atualizado no GitHub.")
        verify_publication(entry, digest)
        state["available"] = True
        log(f"Download verificado: {state['url']}")
    except (OSError, ValueError, KeyError, zipfile.BadZipFile, subprocess.SubprocessError) as error:
        state["error"] = str(error)
        log(f"Publicação pendente: {error}")
    write_json(state_file, state)
    return state


def save_existing_jar(jar: Path | bytes, filename: str, destination: Path) -> Path:
    safe_name = Path(filename).name
    if not re.fullmatch(r"[a-zA-Z0-9_. -]+\.jar", safe_name, re.I):
        raise ValueError("Use um arquivo .jar com nome válido.")
    destination.mkdir(parents=True, exist_ok=True)
    target = destination / safe_name
    if isinstance(jar, Path):
        shutil.copyfile(jar, target)
        sidecar = jar.with_suffix(".source.json")
        if sidecar.is_file():
            shutil.copyfile(sidecar, target.with_suffix(".source.json"))
    else:
        target.write_bytes(jar)
    return target


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("jar", type=Path)
    args = parser.parse_args()
    directory = OUTPUT / uuid.uuid4().hex
    target = save_existing_jar(args.jar, args.jar.name, directory)
    state = publish(target)
    raise SystemExit(int(not state.get("available")))
