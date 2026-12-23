"""Verified Keiyoushi release inputs shared by the panel and the signing runner."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache
import hashlib
import io
import json
import os
from pathlib import Path
import re
import subprocess
from urllib.parse import urlsplit
from xml.etree import ElementTree
from zipfile import ZipFile

import extension_catalogs as catalogs
from mihon_modules import dependencies, MODULE, PREFIX
from usagi_extensions import inspect_apk, locate_aapt2

PROJECT = "keiyoushi/extensions"
SOURCE = PROJECT + "-source"
KEY = "9add655a78e96c4ec7a53ef89dccb557cb5d767489fac5e785d671a5a75d4da2"
PERSONAL = "6e6be06042e9a4a7c641fc5acd2144beae6dee3cba0cb6e09a0d83a20e21508c"
LICENSE = "b40930bbcf80744c86c46a12bc9da056641d722716c378f5659b9e555ef833e1"
ASSET = re.compile(r"https://github\.com/keiyoushi/extensions/releases/download/([\w.-]+)/([\w.-]+)")
ICON = re.compile(
    r"https://cdn\.jsdelivr\.net/gh/keiyoushi/extensions-source@[\w.-]+/"
    r"(?:(?P<module>src/\w+/\w+)|lib-multisrc/[\w-]+)/res/mipmap-(?P<density>xhdpi|xxxhdpi)/ic_launcher\.png"
)
ICON_DENSITIES = {"xhdpi": 320, "xxxhdpi": 640}
CHROMIUM_LICENSE = "8c19aaf4ec1d6a59bb2c946461110cc5aac2bdc5b9d2d79336e46354fc9f1d8a"
CHROMIUM_PATH = "lib/cronetruntime/resources/chromium/LICENSE"
NOTICE = re.compile(r"(?i)(?:^|/)(?:licen[cs]e|notice|copying|copyright|attribution|authors)(?:[.-]|$)")


def sha(data):
    return hashlib.sha256(data).hexdigest()


def api(project, endpoint):
    from mihon_actions import gh

    path = f"repos/{project}/{endpoint}"
    if os.environ.get("GITHUB_ACTIONS") == "true":
        return json.loads(gh("api", path))
    response = catalogs.fetch("https://api.github.com/" + path, 16*1024*1024)
    if response["status"] in {403, 429}:
        return json.loads(gh("api", path))
    if response["status"] != 200 or response["limited"]:
        raise ValueError(f"Consulta ao GitHub falhou (HTTP {response['status']}).")
    return json.loads(response["data"])


def catalog():
    revision = api(PROJECT, "git/ref/heads/repo")["object"]["sha"]
    if not catalogs.REVISION.fullmatch(revision):
        raise ValueError("Revisão oficial inválida.")
    base = f"https://raw.githubusercontent.com/{PROJECT}/{revision}/index."
    with ThreadPoolExecutor(max_workers=2) as pool:
        raw, proto = pool.map(catalogs.content, [base+"json", base+"pb"])
    if json.loads(raw) != catalogs.proto(proto):
        raise ValueError("Os índices modernos do Keiyoushi divergem.")
    parsed = catalogs.parse(base+"json", raw)
    if parsed["fingerprint"] != KEY or any(r["duplicate"] for r in parsed["entries"]):
        raise ValueError("Certificado ou unicidade do catálogo oficial não confirmados.")
    return {r["package"]: dict(r, revision=revision) for r in parsed["entries"]}


def ids(row):
    return sorted(str(s["id"]) for s in row["sources"])


def host_matches(row, host):
    return any((urlsplit(url).hostname or "").removeprefix("www.") == host.removeprefix("www.")
               for source in row["sources"] for url in [source["url"], *source.get("mirrors", [])])


def identity(row):
    return sha(json.dumps({k:v for k,v in row.items() if k != "revision"}, sort_keys=True).encode())


def module_for(row):
    icon = ICON.fullmatch(row["icon"])
    if icon:
        path = icon["module"] or "src/" + row["package"].removeprefix(PREFIX).replace(".", "/")
        if MODULE.fullmatch(path):
            return path
    raise ValueError("Origem do ícone ou módulo oficial não reconhecida.")


def check(row, package, expected_ids):
    if row["package"] != package or not package.startswith(PREFIX) or not ids(row) or ids(row) != sorted(expected_ids):
        raise ValueError("Pacote ou IDs de fontes diferentes. Use a atualização por código.")
    if (row["lib"] not in {"1.4", "1.5", "1.6"} or not row["version"].startswith(row["lib"]+".")
            or not re.fullmatch(r"\d+\.\d+\.\d+", row["version"]) or row["classification"] not in catalogs.WARNINGS):
        raise ValueError("Versão ou API da extensão oficial incompatível.")
    module_for(row)
    tag = ""
    for kind in ("apk", "jar"):
        match = ASSET.fullmatch(row[kind])
        filename = "tachiyomi-" + package.removeprefix(PREFIX) + "-v" + row["version"] + "." + kind
        if not match or match[2] != filename or tag and tag != match[1]:
            raise ValueError("Recursos oficiais ausentes ou de releases diferentes.")
        tag = match[1]
    return tag


@lru_cache(maxsize=3)
def release(tag):
    data = api(PROJECT, "releases/tags/" + tag)
    source = re.search(r"keiyoushi/extensions-source@([0-9a-f]{40})\b", data.get("body") or "")
    if (data["tag_name"] != tag or data["draft"] or data["prerelease"] or not source
            or not source[1].startswith(tag.split("-")[0])):
        raise ValueError("Release sem referência verificável ao código oficial.")
    return source[1], {a["browser_download_url"]: a.get("digest") for a in data["assets"] if a["state"] == "uploaded"}


@lru_cache(maxsize=96)
def component(revision, module):
    endpoint = f"git/trees/{revision}" + (f":{module}?recursive=1" if module else "")
    listing = api(SOURCE, endpoint)
    if listing.get("truncated"):
        raise ValueError("Lista de licenças incompleta.")
    for file in listing["tree"]:
        path = file["path"]
        if module+"/"+path == CHROMIUM_PATH:
            if sha(catalogs.content(f"https://raw.githubusercontent.com/{SOURCE}/{revision}/{CHROMIUM_PATH}")) != CHROMIUM_LICENSE:
                raise ValueError("Licença do Chromium alterada. Revise antes de redistribuir.")
            continue
        if NOTICE.search(path) and (module or path != "LICENSE"):
            raise ValueError(f"Revise a licença específica de {module}/{path} antes de redistribuir.")
    raw = f"https://raw.githubusercontent.com/{SOURCE}/{revision}/"
    if not module:
        if sha(catalogs.content(raw+"LICENSE")) != LICENSE:
            raise ValueError("A licença Apache-2.0 da origem mudou. Revise antes de distribuir.")
        return set()
    build = catalogs.content(raw+module+"/build.gradle.kts").decode()
    if re.search(r"\b(?:api|implementation|runtimeOnly)\s*\(\s*(?!\s*project\()", build):
        raise ValueError(f"Dependência externa em {module}. Confira a licença antes de distribuir.")
    return dependencies(build)


def licenses(revision, module):
    todo, checked = {"", "core", module}, set()
    while todo:
        item = todo.pop()
        checked.add(item)
        todo.update(component(revision, item) - checked)
    return sorted(checked - {""})


def payload(path):
    with ZipFile(path) as archive:
        names = archive.namelist()
        if (len(names) != len(set(names)) or sum(i.file_size for i in archive.infolist()) > catalogs.MAX_ARTIFACT
                or archive.testzip() is not None):
            raise ValueError("Conteúdo ZIP inválido.")
        if any(NOTICE.search(n) for n in names):
            raise ValueError("Aviso específico no artefato. Confirme as condições de redistribuição.")
        return {n: sha(archive.read(n)) for n in names
                if not re.fullmatch(r"META-INF/(?:MANIFEST\.MF|[^/]+\.(?:SF|RSA|EC|DSA))", n, re.I)}


def verify_apk(path, row, fingerprint):
    if catalogs.cert(path) != fingerprint:
        raise ValueError("Certificado do APK divergente.")
    files = payload(path)
    meta = inspect_apk(path, require_usagi_api=False)
    if (meta["package"], meta["versionName"], int(meta["versionCode"]), meta["extensionLib"]) != (
            row["package"], row["version"], row["code"], row["lib"]) or sorted(catalogs.apk_source_ids(path)) != ids(row):
        raise ValueError("Manifesto ou IDs do DEX incompatíveis com o catálogo.")
    return files, meta


def verify_jar(path, row):
    files = payload(path)
    android = "{http://schemas.android.com/apk/res/android}"
    with ZipFile(path) as archive:
        try:
            manifest = ElementTree.fromstring(archive.read("AndroidManifest.xml"))
        except ElementTree.ParseError:
            raise ValueError("Manifesto do JAR inválido.") from None
        if (manifest.get("package") != row["package"] or manifest.get(android+"versionName") != row["version"]
                or manifest.get(android+"versionCode") != str(row["code"]) or not any(n.endswith(".class") for n in files)):
            raise ValueError("JAR incompatível com o APK.")


def metadata(row):
    return dict(packageName=row["package"], versionCode=row["code"], versionName=row["version"],
                extensionLib=row["lib"], name=row["name"], contentWarning=catalogs.WARNINGS.index(row["classification"]),
                sources=[dict(name=s["name"], lang=s["lang"], id=s["id"], baseUrl=s["url"],
                              mirrorUrls=s["mirrors"], **({"message":s["message"]} if s.get("message") else {}))
                         for s in row["sources"]])


def runtime_notice(path):
    with ZipFile(path) as outer:
        runtime = outer.getinfo("assets/cronet-runtime.apk")
        if runtime.file_size > catalogs.MAX_ARTIFACT:
            raise ValueError("Runtime Cronet acima do limite.")
        with ZipFile(io.BytesIO(outer.read(runtime))) as nested:
            notices = [i for i in nested.infolist() if NOTICE.search(i.filename)]
            if len(notices) != 1 or notices[0].filename != "chromium/LICENSE" or notices[0].file_size > 16384:
                raise ValueError("Avisos do runtime Cronet incompletos ou desconhecidos.")
            text = nested.read(notices[0])
            if sha(text) != CHROMIUM_LICENSE:
                raise ValueError("Aviso do Chromium divergente no artefato.")
            return text.decode("utf-8")


def icon_pixels(blob):
    # Android's resource compiler can recompress a PNG without changing a pixel.
    from PIL import Image

    with Image.open(io.BytesIO(blob), formats=["PNG"]) as picture:
        if max(picture.size) > 1024 or picture.is_animated:
            raise ValueError("Dimensões ou animação incompatíveis no ícone.")
        picture.verify()
    with Image.open(io.BytesIO(blob), formats=["PNG"]) as picture:
        return picture.size, picture.convert("RGBA").tobytes()


def verified_icon(directory, icon_path, published):
    if not published.startswith(b"\x89PNG\r\n\x1a\n"):
        raise ValueError("Ícone oficial inválido.")
    with ZipFile(directory/"original.apk") as apk:
        signed = apk.read(icon_path)
    if signed != published:
        with ZipFile(directory/"original.jar") as jar:
            if jar.read(icon_path) != signed or icon_pixels(signed) != icon_pixels(published):
                raise ValueError("O ícone oficial diverge do APK assinado.")
    return signed


def download(row, directory):
    tag = check(row, row["package"], ids(row))
    rev, hashes = release(tag)
    directory.mkdir(parents=True, exist_ok=True)
    verified = {}
    for kind in ("apk", "jar"):
        digest = hashes.get(row[kind]) or ""
        if not re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
            raise ValueError(f"Sem SHA-256 do GitHub para {kind.upper()}. Use o download oficial.")
        path = directory / ("original."+kind)
        if not path.is_file() or sha(path.read_bytes()) != digest[7:]:
            blob = catalogs.content(row[kind], catalogs.MAX_ARTIFACT)
            if sha(blob) != digest[7:]:
                raise ValueError(f"SHA-256 do {kind.upper()} divergente da release oficial.")
            path.write_bytes(blob)
        verified[kind] = digest[7:]
    files, meta = verify_apk(directory/"original.apk", row, KEY)
    verify_jar(directory/"original.jar", row)
    icon = catalogs.content(row["icon"], 1024*1024)
    density = ICON_DENSITIES[ICON.fullmatch(row["icon"])["density"]]
    icon_path = meta["iconPaths"].get(density)
    if not icon_path:
        raise ValueError(f"O APK oficial não contém o ícone de densidade {density} anunciado no catálogo.")
    signed_icon = verified_icon(directory, icon_path, icon)
    if files.get(icon_path) != sha(signed_icon):
        raise ValueError("Ícone do APK alterado durante a validação.")
    (directory/"icon.png").write_bytes(signed_icon)
    if sha((Path(__file__).resolve().parents[1]/"LICENSE").read_bytes().replace(b"\r\n", b"\n")) != LICENSE:
        raise ValueError("Licença de distribuição local divergente.")
    proof = dict(entry=row, tag=tag, source=rev, hashes=verified, certificate=KEY,
                 components=licenses(rev, module_for(row)), license="Apache-2.0")
    if "lib/cronetruntime" in proof["components"] or "assets/cronet-runtime.apk" in files:
        notice = runtime_notice(directory/"original.apk")
        if runtime_notice(directory/"original.jar") != notice:
            raise ValueError("Os avisos do Chromium divergem entre APK e JAR.")
        proof["chromiumNotice"] = notice
    (directory/"official.json").write_text(json.dumps(proof, ensure_ascii=False), "utf-8")
    return proof


def sign(directory, row, keystore, expected_key):
    original = directory/"original.apk"
    if expected_key == KEY or not catalogs.HEX.fullmatch(expected_key):
        raise ValueError("Chave de distribuição inválida.")
    before, _ = verify_apk(original, row, KEY)
    target = directory / row["apk"].split("/")[-1]
    tool = locate_aapt2().parent / ("apksigner.bat" if os.name == "nt" else "apksigner")
    env = os.environ.copy()
    if os.name == "nt" and not (Path(env.get("JAVA_HOME", "")) / "bin/java.exe").is_file():
        env.pop("JAVA_HOME", None)
    result = subprocess.run([str(tool), "sign", "--ks", str(keystore), "--ks-key-alias", os.environ["ALIAS"],
                             "--ks-pass", "env:KEY_STORE_PASSWORD", "--key-pass", "env:KEY_PASSWORD",
                             "--v4-signing-enabled", "false", "--out", str(target), str(original)],
                            env=env, capture_output=True, timeout=90)
    if result.returncode:
        raise ValueError("Falha ao assinar o APK com a chave configurada.")
    if verify_apk(target, row, expected_key)[0] != before:
        raise ValueError("Conteúdo do APK alterado na reassinatura.")
    return target
