"""Read and verify published catalogs without installing or executing artifacts."""
from __future__ import annotations

import ast
from concurrent.futures import ThreadPoolExecutor
import gzip
from functools import lru_cache
import http.client
import hashlib
import io
import ipaddress
import json
import os
import re
import socket
import ssl
import subprocess
import tempfile
import unicodedata
import zipfile
from pathlib import Path
import xml.etree.ElementTree as ET
from urllib.parse import urljoin, urlsplit, urlunsplit

from extension_url import url
from mihon_git import REPOSITORY
from site_pending import safe_url
from usagi_extensions import locate_aapt2, inspect_apk
from usagi_publish import RAW_URL as USAGI, CATALOG_URL

MIHON = f"https://raw.githubusercontent.com/{REPOSITORY}/repo"
FUTON = f"https://cdn.jsdelivr.net/gh/{REPOSITORY}@repo/index.min.json"
URLS = {"Mihon": MIHON + "/index.pb", "Tachiyomi": MIHON + "/index.min.json",
        "TachiyomiSY": MIHON + "/index.pb", "Futon": FUTON, "Usagi": CATALOG_URL}
MAX_CATALOG = 4 * 1024 * 1024
MAX_ARTIFACT = 64 * 1024 * 1024
PACKAGE = re.compile(r"[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)+")
HEX = re.compile(r"[a-fA-F0-9]{64}")
REVISION = re.compile(r"[0-9a-f]{40}")
WARNINGS = ("UNSPECIFIED", "SAFE", "MIXED", "NSFW")


def check_public(value):
    parts = urlsplit(value)
    url(urlunsplit(parts._replace(query="", fragment="")))
    if len(value) > 1800 or any(c.isspace() for c in value) or parts.port not in (None, 80, 443):
        raise ValueError("Informe um endereço HTTP(S) público nas portas 80 ou 443.")
    addresses = {entry[4][0] for entry in socket.getaddrinfo(parts.hostname, parts.port or 443, type=socket.SOCK_STREAM)}
    if not addresses or any(not ipaddress.ip_address(address).is_global for address in addresses):
        raise ValueError("Endereços locais e privados estão fora das verificações.")
    return sorted(addresses, key=lambda address: (":" in address, address))


def fetch(address, cap=MAX_CATALOG, *, headers=None, method="GET"):
    redirects = []
    for _ in range(5):
        addresses = check_public(address)
        parts = urlsplit(address)
        secure = parts.scheme == "https"
        if secure:
            connection = http.client.HTTPSConnection(parts.hostname, parts.port, timeout=7,
                                                     context=ssl.create_default_context())
        else:
            connection = http.client.HTTPConnection(parts.hostname, parts.port, timeout=7)
        # Use the address validated above while retaining the URL hostname for Host, TLS and SNI.
        connection._create_connection = lambda endpoint, *args: socket.create_connection((addresses[0], endpoint[1]), *args)
        target = urlunsplit(("", "", parts.path or "/", parts.query, ""))
        try:
            connection.request(method, target, headers={
                "User-Agent": "PainelLocalExtensoes/1.0", "Accept-Encoding": "identity",
                "Cache-Control": "no-cache", **(headers or {}),
            })
            with connection.getresponse() as response:
                if response.status in (301, 302, 303, 307, 308) and response.headers.get("Location"):
                    redirected = urljoin(address, response.headers["Location"])
                    if secure and not redirected.startswith("https:"):
                        raise ValueError("Redirecionamento HTTPS para HTTP.")
                    redirects.append(redirected)
                    address = redirected
                    continue
                data = response.read(cap + 1)
                return {"status": response.status, "url": address, "redirects": redirects,
                        "dns": addresses, "https": secure, "data": data[:cap], "limited": len(data) > cap,
                        "headers": response.headers}
        finally:
            connection.close()
    raise ValueError("Limite de redirecionamentos excedido.")


def content(address, cap=MAX_CATALOG, **kwargs):
    result = fetch(address, cap, **kwargs)
    if result["status"] != 200 or result["limited"]:
        raise ValueError(f"Resposta HTTP {result['status']} ou arquivo maior que o limite.")
    return result["data"]


@lru_cache(maxsize=1)
def index_type():
    # The existing publisher binding requires its protoc version at import time.
    # Read its descriptor with the public runtime API to support older local runtimes.
    from google.protobuf import descriptor_pool, message_factory

    binding = Path(__file__).resolve().parents[1] / ".github/scripts/index_pb2.py"
    tree = ast.parse(binding.read_text(encoding="utf-8"))
    descriptor = next(node.value.args[0] for node in tree.body
                      if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "DESCRIPTOR" for t in node.targets))
    pool = descriptor_pool.DescriptorPool()
    pool.AddSerializedFile(ast.literal_eval(descriptor))
    return message_factory.GetMessageClass(pool.FindMessageTypeByName("Index"))


def proto(raw):
    if raw.startswith(b"\x1f\x8b"):
        with gzip.GzipFile(fileobj=io.BytesIO(raw)) as data:
            raw = data.read(MAX_CATALOG + 1)
    if len(raw) > MAX_CATALOG:
        raise ValueError("Protobuf descompactado maior que o limite.")
    from google.protobuf.json_format import MessageToDict
    from google.protobuf.message import DecodeError

    index = index_type()()
    try:
        index.ParseFromString(raw)
    except DecodeError:
        raise ValueError("Protobuf inválido.") from None
    return MessageToDict(index)


def integer(value, *, bits=64):
    if type(value) is int:
        number = value
    elif isinstance(value, str) and re.fullmatch(r"[0-9]+", value):
        number = int(value)
    else:
        raise ValueError("Identificador ou código de versão deve ser um inteiro exato.")
    if not 0 <= number < 2**(bits - 1):
        raise ValueError("Identificador ou código de versão fora do intervalo.")
    return number


def warning(value):
    if isinstance(value, str) and value.startswith("CONTENT_WARNING_"):
        value = value.removeprefix("CONTENT_WARNING_")
        if value in WARNINGS:
            return value
    elif value is not None:
        code = integer(value, bits=32)
        if code < len(WARNINGS):
            return WARNINGS[code]
    return "UNSPECIFIED" if value is None else ""

def parse(address, payload):
    value = proto(payload) if urlsplit(address).path.endswith(".pb") else json.loads(payload)
    if isinstance(value, list):
        kind, data, key = "Legado Mihon", value, ""
    elif isinstance(value, dict) and isinstance(value.get("extensionList"), dict):
        data = value["extensionList"].get("extensions", [])
        key = value.get("signingKey", "")
        kind = "Índice moderno" if urlsplit(address).path.endswith(".pb") or key else "JSON de extensões"
        if not isinstance(value.get("name"), str) or key and not HEX.fullmatch(key):
            raise ValueError("Metadados ou fingerprint do catálogo inválidos.")
    else:
        raise ValueError("Formato de catálogo não reconhecido.")
    if not isinstance(data, list) or len(data) > 5000:
        raise ValueError("Lista de extensões inválida.")
    entries = []
    seen = set()
    for item in data:
        if kind == "Legado Mihon" and not re.fullmatch(r"[A-Za-z0-9._-]+\.apk", item["apk"]):
            raise ValueError("Nome de APK legado inválido.")
        package = item.get("pkg") if kind == "Legado Mihon" else item.get("packageName")
        code = integer(item.get("code") if kind == "Legado Mihon" else item.get("versionCode"))
        version = item.get("version") if kind == "Legado Mihon" else item.get("versionName")
        resources = item.get("resources", {})
        apk = urljoin(address, "apk/" + item["apk"]) if kind == "Legado Mihon" else resources.get("apkUrl", "")
        jar = resources.get("jarUrl", "")
        icon = urljoin(address, "icon/" + package + ".png") if kind == "Legado Mihon" else resources.get("iconUrl", "")
        if not PACKAGE.fullmatch(package or "") or code <= 0 or not isinstance(version, str) or not version or not (apk or jar) or not isinstance(item.get("name"), str):
            raise ValueError("Pacote, artefato ou versão inválidos no catálogo.")
        for endpoint in (apk, jar, icon):
            if endpoint:
                url(endpoint)
        sources = [{"id": str(integer(s["id"])), "name": s["name"],
                    "lang": s.get("lang") or s.get("language", ""), "url": s.get("baseUrl") or s.get("homeUrl", ""),
                    "mirrors": s.get("mirrorUrls", []), "message": s.get("message", "")}
                   for s in item.get("sources", [])]
        if (not sources or not all(s["id"].isdigit() and s["name"] and s["lang"] for s in sources)
                or len({s["id"] for s in sources}) != len(sources)):
            raise ValueError("Identificadores ou metadados de fontes inválidos.")
        classification = integer(item.get("nsfw", 0), bits=32) if kind == "Legado Mihon" else warning(item.get("contentWarning"))
        entries.append({"name": item["name"], "package": package, "code": code, "version": version,
                        "classification": classification, "sources": sources,
                        "apk": apk, "jar": jar, "icon": icon, "lib": item.get("extensionLib") or ".".join(version.split(".")[:2]),
                        "duplicate": package in seen})
        seen.add(package)
    if any(row["duplicate"] for row in entries) and address.startswith((MIHON, USAGI, FUTON)):
        raise ValueError("Pacote repetido no catálogo pessoal.")
    if kind == "JSON de extensões" and entries and all(row["jar"] and not row["apk"] for row in entries):
        kind = "JSON Usagi"
    metadata = {field: value.get(field) for field in ("badgeLabel", "contact", "iconUrl")} if isinstance(value, dict) else {}
    return {"format": kind, "name": value.get("name", "") if isinstance(value, dict) else "",
            "fingerprint": key, "entries": entries, "url": address, "metadata": metadata}


def read(address):
    try:
        if urlsplit(address).path.endswith("/repo.json"):
            meta = json.loads(content(address))
            target = urljoin(address, meta["index_v2"])
            if not urlsplit(target).path.endswith(".pb"):
                raise ValueError("O apontador index_v2 precisa referenciar o índice Protobuf.")
            result = read(target)
            fingerprint = meta.get("meta", {}).get("signingKeyFingerprint", "")
            if fingerprint and fingerprint.lower() != result["fingerprint"].lower():
                raise ValueError("O fingerprint do repositório diverge do índice.")
            return result
        return parse(address, content(address))
    except (TypeError, KeyError, AttributeError, OverflowError):
        raise ValueError("O catálogo contém campos com formato inválido.") from None


def cert(apk):
    directory = locate_aapt2().parent
    tool = directory / ("apksigner.bat" if os.name == "nt" else "apksigner")
    env = os.environ.copy()
    if os.name == "nt" and not (Path(env.get("JAVA_HOME", "")) / "bin/java.exe").is_file():
        env.pop("JAVA_HOME", None)
    process = subprocess.run([str(tool), "verify", "--print-certs", str(apk)], env=env,
                             capture_output=True, text=True, timeout=35)
    matches = set(re.findall(r"(?:Signer #\d+|V\d+(?:\.\d+)? Signer):? certificate SHA-256 digest:\s*([a-fA-F0-9]{64})",
                             process.stdout, flags=re.I))
    if process.returncode or len(matches) != 1:
        raise ValueError("Não foi possível validar a assinatura única do APK.")
    return matches.pop().lower()


def apk_payload(blob):
    with zipfile.ZipFile(io.BytesIO(blob)) as archive:
        files = [item for item in archive.infolist() if not item.is_dir() and item.filename.endswith(".apk")]
        if len(files) != 1 or files[0].file_size > MAX_ARTIFACT:
            raise ValueError("JAR sem APK interno válido.")
        return archive.read(files[0])


def apk_source_ids(apk):
    tools = locate_aapt2().parent
    dexdump = tools / ("dexdump.exe" if os.name == "nt" else "dexdump")
    ids_by_class = {}
    entrypoint = "Lkeiyoushi/source/Generated;"
    sources = {entrypoint}
    with tempfile.TemporaryDirectory(prefix="mihon-dex-") as folder, zipfile.ZipFile(apk) as archive:
        dexes = [entry for entry in archive.infolist() if re.fullmatch(r"classes(?:[2-9]|[1-9][0-9]+)?\.dex", entry.filename)]
        if not dexes or sum(entry.file_size for entry in dexes) > MAX_ARTIFACT:
            raise ValueError("DEX do APK ausente ou acima do limite.")
        for dex in dexes:
            raw = Path(folder) / dex.filename
            raw.write_bytes(archive.read(dex))
            process = subprocess.run([str(dexdump), "-d", str(raw)], capture_output=True, text=True,
                                     encoding="utf-8", errors="replace", timeout=35)
            if process.returncode:
                raise ValueError("Não foi possível extrair os IDs do DEX do APK.")
            descriptor = ""
            method = ""
            for line in process.stdout.splitlines():
                if "Class descriptor" in line:
                    match = re.search(r"'(L[^']+;)'", line)
                    descriptor = match[1] if match else ""
                    method = ""
                elif re.search(r"\|\[[a-fA-F0-9]+\]", line):
                    method = line
                elif descriptor == entrypoint and ".createSources:" in method and "new-instance" in line:
                    match = re.search(r"(L[^;\s]+;)", line)
                    if match:
                        sources.add(match[1])
                elif ".getId:()J" in method and "const-wide" in line:
                    encoded = re.search(r"// #([a-fA-F0-9]+)\s*$", line)
                    if encoded:
                        number = int(encoded[1], 16)
                        if "/high16" in line:
                            number <<= 48
                        ids_by_class.setdefault(descriptor, set()).add(str(number))

    return set().union(*(ids_by_class.get(source, set()) for source in sources))


def artifact(entry, platform, fingerprint="", *, checksums=None):
    address = entry["jar" if platform == "usagi" else "apk"]
    blob = content(address, MAX_ARTIFACT)
    if platform == "usagi":
        relative = "jar/" + address.rsplit("/", 1)[-1]
        if checksums is None or checksums.get(relative) != hashlib.sha256(blob).hexdigest():
            raise ValueError("SHA256SUMS ausente ou divergente do JAR.")
        blob = apk_payload(blob)
    with tempfile.TemporaryDirectory(prefix="painel-verifica-") as folder:
        path = Path(folder) / "extension.apk"
        path.write_bytes(blob)
        metadata = inspect_apk(path, require_usagi_api=platform == "usagi")
        signature = cert(path)
        if platform == "mihon" and re.search(r"/[0-9a-f]{40}/apk/", address):
            expected_ids = {source["id"] for source in entry["sources"]}
            actual_ids = apk_source_ids(path)
            if expected_ids != actual_ids:
                raise ValueError(f"IDs do APK divergentes: esperados {sorted(expected_ids)}, encontrados {sorted(actual_ids)}.")
    for field, want in (("package", entry["package"]), ("versionCode", entry["code"]),
                        ("versionName", entry["version"]), ("extensionLib", entry["lib"])):
        if str(metadata[field]) != str(want):
            raise ValueError(f"Manifesto APK · {field} · esperado {want!r} · recebido {metadata[field]!r}.")
    if fingerprint and signature != fingerprint.lower():
        raise ValueError(f"Certificado do APK: esperado {fingerprint.lower()}, recebido {signature}.")
    if entry["icon"] and not content(entry["icon"], 1024 * 1024).startswith(b"\x89PNG\r\n\x1a\n"):
        raise ValueError("Ícone publicado inválido.")
    has_jar = platform == "mihon" and bool(entry.get("jar"))
    if has_jar:
        bundle = content(entry["jar"], MAX_ARTIFACT)
        with zipfile.ZipFile(io.BytesIO(bundle)) as archive:
            if (not any(name.endswith(".class") for name in archive.namelist())
                    or sum(item.file_size for item in archive.infolist()) > MAX_ARTIFACT
                    or archive.getinfo("AndroidManifest.xml").file_size > 512 * 1024 or archive.testzip() is not None):
                raise ValueError("JAR do catálogo Mihon incompleto.")
            try:
                manifest = ET.fromstring(archive.read("AndroidManifest.xml"))
            except ET.ParseError:
                raise ValueError("Manifesto do JAR inválido.") from None
            namespace = "{http://schemas.android.com/apk/res/android}"
            if (manifest.get("package") != entry["package"]
                    or manifest.get(namespace + "versionCode") != str(entry["code"])
                    or manifest.get(namespace + "versionName") != entry["version"]):
                raise ValueError("Metadados do JAR Mihon divergem do catálogo.")
    return {"version": entry["version"], "certificate": signature, "api": metadata["extensionLib"], "mihonJar": has_jar}


def checksums():
    return {line.split("  ", 1)[1]: line.split("  ", 1)[0] for line in
            content(USAGI + "/SHA256SUMS").decode().splitlines() if "  " in line}


class CatalogDivergence(ValueError):
    pass


def repo_revision():
    endpoint = f"repos/{REPOSITORY}/commits/repo"
    result = fetch("https://api.github.com/" + endpoint, 512 * 1024,
                   headers={"Accept": "application/vnd.github+json"})
    if result["status"] == 200 and not result["limited"]:
        revision = json.loads(result["data"]).get("sha")
    elif result["status"] in {403, 429}:
        from mihon_actions import gh

        revision = gh("api", endpoint, "--jq", ".sha")
    else:
        raise ValueError(f"Resposta HTTP {result['status']} ou tamanho inesperado ao consultar a branch repo.")
    if not isinstance(revision, str) or not REVISION.fullmatch(revision):
        raise ValueError("SHA da branch repo do Mihon inválido.")
    return revision


def mismatch(revision, filename, field, expected, observed, entry=None):
    extension = f"{entry['name']} ({entry['package']})" if entry else "repositório Mihon"
    raise CatalogDivergence(f"{extension} · {filename} · {field} · esperado {expected!r} · recebido {observed!r} · repo {revision}. Repita a verificação para consultar a revisão atual.")


def repo_resource(address, revision):
    base = MIHON.rsplit("/", 1)[0]
    for prefix in (MIHON, f"https://github.com/{REPOSITORY}/raw/repo", f"{base}/{revision}"):
        if address.startswith(prefix + "/"):
            relative = address.removeprefix(prefix + "/")
            if re.fullmatch(r"(?:apk|jar|icon)/[A-Za-z0-9._-]+", relative):
                return relative
    return address


def comparable_name(name, legacy=False):
    return " ".join(unicodedata.normalize("NFC", name.removeprefix("Tachiyomi: ") if legacy else name).split())


def source_metadata(entry, modern):
    return {s["id"]: (comparable_name(s["name"]), s["lang"].lower(), s["url"].rstrip("/"),
                       tuple(url.rstrip("/") for url in s["mirrors"]) if modern else (), s["message"] if modern else "")
            for s in entry["sources"]}


def compare_entries(reference, actual, filename, revision):
    modern = filename != "index.min.json"
    expected = {e["package"]: e for e in reference["entries"]}
    observed = {}
    for e in actual["entries"]:
        if e["package"] in observed:
            mismatch(revision, filename, "pacote duplicado", "uma entrada", e["package"], e)
        observed[e["package"]] = e
    for package in sorted(expected.keys() | observed.keys()):
        if package not in expected or package not in observed:
            mismatch(revision, filename, "presença do pacote", package in expected, package in observed,
                     expected.get(package) or observed[package])
        first, second = expected[package], observed[package]
        fields = {"nome": (comparable_name(first["name"]), comparable_name(second["name"], not modern)),
                  "APK": (repo_resource(first["apk"], revision), repo_resource(second["apk"], revision)),
                  "ícone": (repo_resource(first["icon"], revision), repo_resource(second["icon"], revision)),
                  "classificação": (first["classification"] if modern else int(first["classification"] == "NSFW"),
                                    second["classification"])}
        if modern:
            fields["JAR"] = (repo_resource(first["jar"], revision), repo_resource(second["jar"], revision))
        fields.update({k: (first[k], second[k]) for k in ("code", "version", "lib")})
        for field, (wanted, value) in fields.items():
            if wanted != value:
                mismatch(revision, filename, field, wanted, value, first)
        left, right = source_metadata(first, modern), source_metadata(second, modern)
        if left.keys() != right.keys():
            mismatch(revision, filename, "IDs das fontes", sorted(left), sorted(right), first)
        for ident in left:
            for field, wanted, value in zip(("nome", "idioma", "domínio", "espelhos", "mensagem"), left[ident], right[ident]):
                if wanted != value:
                    mismatch(revision, filename, f"fonte {ident} · {field}", wanted, value, first)


def compare(personal):
    if personal == "Usagi":
        return read(CATALOG_URL)
    if personal == "Futon":
        return read(FUTON)
    revision = repo_revision()
    base = MIHON.rsplit("/", 1)[0] + "/" + revision
    names = ("index.pb", "index.json", "index.min.json", "repo.json")

    def load_file(name):
        address = f"{base}/{name}"
        try:
            raw = content(address)
            return json.loads(raw) if name == "repo.json" else parse(address, raw)
        except (ValueError, OSError, http.client.HTTPException, TypeError, KeyError, OverflowError) as error:
            raise ValueError(f"{name} · repo {revision} · {error}. Repita a verificação.") from error

    with ThreadPoolExecutor(max_workers=4) as pool:
        current, modern, legacy, metadata = pool.map(load_file, names)
    meta = metadata.get("meta", {})
    fingerprint = current["fingerprint"].lower()
    if not HEX.fullmatch(fingerprint):
        mismatch(revision, "index.pb", "fingerprint", "SHA-256 hexadecimal", fingerprint)
    if current["name"] != modern["name"]:
        mismatch(revision, "index.json", "nome do repositório", current["name"], modern["name"])
    for field, value in current["metadata"].items():
        observed = modern["metadata"].get(field)
        if (value or None) != (observed or None):
            mismatch(revision, "index.json", field, value, observed)
    website = (current["metadata"].get("contact") or {}).get("website")
    if website and website != meta.get("website"):
        mismatch(revision, "repo.json", "website", website, meta.get("website"))
    if fingerprint != modern["fingerprint"].lower():
        mismatch(revision, "index.json", "fingerprint", fingerprint, modern["fingerprint"])
    if meta.get("name") != current["name"]:
        mismatch(revision, "repo.json", "nome do repositório", current["name"], meta.get("name"))
    if str(meta.get("signingKeyFingerprint", "")).lower() != fingerprint:
        mismatch(revision, "repo.json", "fingerprint", fingerprint, meta.get("signingKeyFingerprint"))
    target = metadata.get("index_v2")
    if target not in {MIHON + "/index.pb", f"https://github.com/{REPOSITORY}/raw/repo/index.pb", base + "/index.pb"}:
        mismatch(revision, "repo.json", "index_v2", MIHON + "/index.pb", target)
    compare_entries(current, current, "index.pb", revision)
    compare_entries(current, modern, "index.json", revision)
    compare_entries(current, legacy, "index.min.json", revision)
    selected = legacy if personal == "Tachiyomi" else current
    for entry in selected["entries"]:
        for field in ("apk", "jar", "icon"):
            if entry[field]:
                resource = repo_resource(entry[field], revision)
                if not resource.startswith(field + "/"):
                    mismatch(revision, selected["url"].rsplit("/", 1)[-1], field, f"recurso Mihon em {field}/", resource, entry)
                entry[field] = f"{base}/{resource}"
    return {**selected, "fingerprint": fingerprint, "revision": revision}


def probe(address, name="", theme=""):
    try:
        result = fetch(address, 256 * 1024)
    except (OSError, ValueError, http.client.HTTPException) as error:
        return {"status": "Indisponível", "detail": str(error)}
    data = result.pop("data").decode("utf-8", "replace")
    result.pop("headers")
    result.pop("limited")
    result["url"] = safe_url(result["url"])
    result["redirects"] = [safe_url(link) for link in result["redirects"]]
    code = result.pop("status")
    from auto_add_site import available_themes, detect_theme

    identified = detect_theme(data, available_themes()) if code == 200 and theme else None
    title = re.search(r"<title[^>]*>([^<]{1,250})", data, re.I)
    norm = lambda value: re.sub(r"[\W_]", "", value.casefold())
    brand = bool(title and len(norm(name)) >= 4 and norm(name) in norm(title[1]))
    hosts = [urlsplit(link).hostname or "" for link in (address, result["url"])]
    redirected = hosts[0].removeprefix("www.") != hosts[1].removeprefix("www.")
    if code in (401, 403, 429, 503) or "cf-chl-" in data or "captcha" in (title[1].lower() if title else ""):
        status = "Interação necessária"
    elif code != 200:
        status = "Indisponível"
    elif theme and identified and identified != theme:
        status = "Incompatível"
    else:
        status = "Domínio alterado" if redirected else "Parcialmente funcional"
    return {**result, "status": status, "http": code, "template": identified, "brand": brand,
            "detail": "Sondagem HTTP/DNS/TLS. Pesquisa, detalhes e capítulos requerem um teste da fonte."}
