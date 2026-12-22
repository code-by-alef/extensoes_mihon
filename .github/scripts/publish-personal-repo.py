import gzip
import json
import os
import re
import shutil
import subprocess
import sys
import xml.etree.ElementTree as ET
from functools import cache
from pathlib import Path
from zipfile import BadZipFile, ZipFile

from personal_build import BUNDLE, MODULE, save, summary

import distribution
import index_pb2
from google.protobuf import json_format
from mihon_git import ASSETS_URL as REPO_RAW_BASE_URL, GITHUB_URL as REPOSITORY_WEBSITE, RAW_URL

APPLICATION_ICON_320_REGEX = re.compile(
    r"^application-icon-320:'([^']+)'", re.MULTILINE
)
APPLICATION_ICON_640_REGEX = re.compile(
    r"^application-icon-640:'([^']+)'", re.MULTILINE
)
CERTIFICATE_SHA256_REGEX = re.compile(
    r"certificate SHA-256 digest:\s*([0-9a-fA-F]{64})",
)
LANGUAGE_REGEX = re.compile(r"tachiyomi-([^.]+)")

INDEX_V2_URL = f"{RAW_URL}/index.pb"
REPOSITORY_ICON_FILE = "android-chrome-192x192.png"
REPOSITORY_ICON_URL = f"{RAW_URL}/{REPOSITORY_ICON_FILE}"
SOURCE_DIR = Path(__file__).resolve().parents[2]
REPO_DIR = Path.cwd()


@cache
def android_build_tool(executable: str) -> Path:
    for variable in ("ANDROID_HOME", "ANDROID_SDK_ROOT"):
        sdk_root = os.getenv(variable)
        if not sdk_root:
            continue
        candidates = list((Path(sdk_root) / "build-tools").glob(f"*/{executable}"))
        if candidates:
            return max(
                candidates,
                key=lambda path: [
                    int(part) for part in re.findall(r"\d+", path.parent.name)
                ],
            )

    executable_on_path = shutil.which(executable)
    if executable_on_path:
        return Path(executable_on_path)

    raise FileNotFoundError(
        f"{executable} not found in ANDROID_HOME, ANDROID_SDK_ROOT, or PATH"
    )


def aapt() -> Path:
    return android_build_tool("aapt.exe" if os.name == "nt" else "aapt")


def apksigner() -> Path:
    return android_build_tool("apksigner.bat" if os.name == "nt" else "apksigner")


def get_certificate_sha256(apk: Path) -> str:
    env = os.environ.copy()
    if os.name == "nt" and not (Path(env.get("JAVA_HOME", "")) / "bin/java.exe").is_file():
        env.pop("JAVA_HOME", None)
    result = subprocess.run(
        [str(apksigner()), "verify", "--print-certs", str(apk)],
        env=env, capture_output=True,
        text=True,
        check=False,
    )
    output = result.stdout + result.stderr
    if result.returncode != 0:
        raise ValueError(f"apksigner failed for {apk.name}:\n{output.strip()}")

    match = CERTIFICATE_SHA256_REGEX.search(output)
    if match is None:
        raise ValueError(
            f"{apk.name}: APK signing certificate not found in apksigner output:\n"
            f"{output.strip()}"
        )
    return match.group(1).lower()


def get_legacy_lang(apk_name: str, sources: list[dict]) -> str:
    lang = LANGUAGE_REGEX.search(apk_name).group(1)
    if len(sources) == 1:
        source_language = sources[0]["lang"]
        if (
            source_language != lang
            and source_language not in {"all", "other"}
            and lang not in {"all", "other"}
        ):
            lang = source_language
    return lang


class SigningError(ValueError):
    pass


def candidate(row, directory, expected_key):
    module, package_name = row["module"], row["package"]
    if not MODULE.fullmatch(module) or not re.fullmatch(r"eu\.kanade\.tachiyomi\.extension\.[\w.]+", package_name):
        raise ValueError("Módulo ou pacote inválido")
    if row.get("method") == "official":
        import official_release as official

        request = row["request"]
        proof = json.loads((directory/"official.json").read_text("utf-8"))
        entry = proof["entry"]
        official.check(entry, package_name, request["ids"])
        if (request["method"] != "official" or expected_key != official.PERSONAL
                or official.identity(entry) != request["identity"]
                or official.module_for(entry) != module or proof["source"] != request["source"]
                or proof["hashes"] != request["hashes"] or proof["certificate"] != official.KEY):
            raise SigningError("Origem não autorizada ou chave pessoal incompatível.")
        original, jar = directory/"original.apk", directory/"original.jar"
        apk = directory / entry["apk"].split("/")[-1]
        if (official.sha(original.read_bytes()) != proof["hashes"]["apk"]
                or official.sha(jar.read_bytes()) != proof["hashes"]["jar"]
                or official.verify_apk(original, entry, official.KEY)[0] != official.verify_apk(apk, entry, expected_key)[0]):
            raise SigningError("Integridade ou conteúdo divergente após reassinatura.")
        info = official.metadata(entry)
    else:
        info = json.loads((directory/"keiyoushi-source-info.json").read_text(encoding="utf-8"))
        release = json.loads((directory/"output-metadata.json").read_text(encoding="utf-8"))
        element, = release["elements"]
        apk, = directory.glob("*.apk")
        jar, = directory.glob("*.jar")
        if (release["applicationId"] != package_name or info["module"] != module[4:].replace("/", ".")
                or release["variantName"] != "release" or element["outputFile"] != apk.name
                or element["versionCode"] != info["versionCode"] or element["versionName"] != info["versionName"]):
            raise ValueError("Metadados de release divergentes")
    version = info["versionName"]
    if not re.fullmatch(r"[0-9]+(?:\.[0-9]+)+", version):
        raise ValueError("Versão de release inválida")
    stem = "tachiyomi-" + package_name.removeprefix("eu.kanade.tachiyomi.extension.") + "-v" + version
    apk_name, jar_name = stem+".apk", stem+".jar"
    if (info["packageName"] != package_name or apk.name.replace("-release.apk", ".apk") != apk_name or
        (row.get("method") != "official" and jar.name.replace("-release.jar", ".jar") != jar_name) or not info["sources"]):
        raise ValueError("Identidade ou metadados de release divergentes")
    try:
        fingerprint = get_certificate_sha256(apk)
        if expected_key and expected_key != fingerprint:
            raise ValueError("Certificado diferente da chave do catálogo")
    except ValueError as error:
        raise SigningError(str(error)) from error

    badging = subprocess.check_output([aapt(), "dump", "--include-meta-data", "badging", apk], encoding="utf-8", errors="replace")
    identity = re.search(r"^package: name='([^']+)' versionCode='(\d+)' versionName='([^']+)'", badging, re.M)
    if not identity or identity.groups() != (package_name, str(info["versionCode"]), version):
        raise ValueError("Manifesto do APK divergente")
    with ZipFile(apk) as archive:
        if "classes.dex" not in archive.namelist() or archive.testzip():
            raise ValueError("APK incompleto")
        icons = []
        for pattern in (APPLICATION_ICON_320_REGEX, APPLICATION_ICON_640_REGEX):
            match = pattern.search(badging)
            if not match:
                raise ValueError("Ícone obrigatório ausente")
            icons.append(archive.read(match[1]))
        if not all(icons):
            raise ValueError("Ícone vazio")
    with ZipFile(jar) as archive:
        manifest = ET.fromstring(archive.read("AndroidManifest.xml"))
        android = "{http://schemas.android.com/apk/res/android}"
        if (manifest.get("package") != package_name or manifest.get(android+"versionCode") != str(info["versionCode"])
            or manifest.get(android+"versionName") != version or archive.testzip()
            or not any(name.endswith(".class") for name in archive.namelist())):
            raise ValueError("Manifesto ou conteúdo do JAR divergente")
    sources = info["sources"]
    v2 = (
        index_pb2.Extension(
            name=info["name"],
            packageName=package_name,
            resources=index_pb2.Resources(
                apkUrl=f"{REPO_RAW_BASE_URL}/apk/{apk_name}",
                iconUrl=f"{REPO_RAW_BASE_URL}/icon/{package_name}.png",
                jarUrl=f"{REPO_RAW_BASE_URL}/jar/{jar_name}",
            ),
            extensionLib=info["extensionLib"],
            versionCode=info["versionCode"],
            versionName=info["versionName"],
            contentWarning=info["contentWarning"],
            sources=[
                index_pb2.Source(
                    id=int(source["id"]),
                    name=source["name"],
                    language=source["lang"],
                    homeUrl=source["baseUrl"],
                    mirrorUrls=source.get("mirrorUrls", []),
                    **({"message":source["message"]} if source.get("message") else {}),
                )
                for source in sources
            ],
        )
    )
    v1 = (
        {
            "name": f"Tachiyomi: {info['name']}",
            "pkg": package_name,
            "apk": apk_name,
            "lang": get_legacy_lang(apk_name, sources),
            "code": info["versionCode"],
            "version": info["versionName"],
            "nsfw": 1 if info["contentWarning"] > 2 else 0,
            "sources": [
                {
                    "name": source["name"],
                    "lang": source["lang"],
                    "id": str(source["id"]),
                    "baseUrl": source["baseUrl"],
                }
                for source in sources
            ],
        }
    )

    return v1, v2, fingerprint, apk, jar, icons


def by_package(entries, key):
    result = {key(item): item for item in entries}
    if len(result) != len(entries):
        raise ValueError("Pacotes duplicados no catálogo")
    return result


def catalogs(repo):
    pb = index_pb2.Index()
    pb.ParseFromString(gzip.decompress((repo/"index.pb").read_bytes()))
    pretty = json_format.Parse((repo/"index.json").read_text(encoding="utf-8"), index_pb2.Index())
    legacy = by_package(json.loads((repo/"index.min.json").read_text(encoding="utf-8")), lambda i: i["pkg"])
    meta = json.loads((repo/"repo.json").read_text(encoding="utf-8"))
    modern = by_package(pb.extensionList.extensions, lambda i: i.packageName)
    if (pb != pretty or modern.keys() != legacy.keys() or not pb.signingKey or
        pb.signingKey != meta["meta"]["signingKeyFingerprint"] or
        meta["index_v2"] not in (INDEX_V2_URL, f"{REPO_RAW_BASE_URL}/index.pb") or
        pb.contact.website != REPOSITORY_WEBSITE or meta["meta"]["website"] != REPOSITORY_WEBSITE or
        pb.iconUrl != REPOSITORY_ICON_URL):
        raise ValueError("Os índices existentes ou a chave do repositório divergem")
    for pkg, item in legacy.items():
        ext = modern[pkg]
        if (item["code"] != ext.versionCode or item["version"] != ext.versionName or
            [str(s.id) for s in ext.sources] != [str(s["id"]) for s in item["sources"]]):
            raise ValueError(f"Índices divergentes para {pkg}")
        for sub, url, filename in (("apk", ext.resources.apkUrl, item["apk"]),
                                   ("jar", ext.resources.jarUrl, item["apk"][:-4]+".jar"),
                                   ("icon", ext.resources.iconUrl, pkg+".png")):
            path = repo / sub / filename
            if (Path(filename).name != filename or url != f"{REPO_RAW_BASE_URL}/{sub}/{filename}" or
                not path.is_file() or not path.stat().st_size):
                raise ValueError(f"Recurso ausente ou inválido para {pkg}: {sub}")
    return legacy, pb, meta


def publish_valid(rows, bundle, repo, fresh=False):
    if fresh and not any(p.name != ".git" for p in repo.iterdir()):
        old, index, meta = {}, index_pb2.Index(), {}
    else:
        old, index, meta = catalogs(repo)
    legacy = old.copy()
    modern = by_package(index.extensionList.extensions, lambda i: i.packageName)
    certificate = index.signingKey
    policies = distribution.read(repo)
    accepted = {}
    changes = {}
    for row in rows:
        if row["status"] != "built":
            continue
        try:
            if not MODULE.fullmatch(row["module"]):
                raise ValueError("Módulo inválido")
            data = candidate(row, bundle / row["module"], certificate)
            item, ext, key, apk, jar, icons = data
            pkg = item["pkg"]
            request = row.get("request", {})
            source_ids = sorted(s["id"] for s in item["sources"])
            if request:
                if (request["module"] != row["module"] or request["package"] != pkg or request["code"] != item["code"]
                        or request["ids"] != source_ids or request["method"] != row.get("method", "custom")
                        or subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip() != request["base"]):
                    raise ValueError("A distribuição mudou desde a autorização.")
                if any(s["id"] in source_ids for k, other in old.items() if k != pkg for s in other["sources"]):
                    raise ValueError("ID já utilizado por outra extensão.")
            distribution.guard(policies.get(pkg), item["code"], source_ids, method=row.get("method", "local"),
                               authorize=bool(request))
            if pkg in accepted or (pkg in old and old[pkg]["code"] > item["code"]):
                raise ValueError("Pacote duplicado ou tentativa de regressão da versão")
            if pkg in old:
                if not {s["id"] for s in old[pkg]["sources"]}.issubset({s["id"] for s in item["sources"]}):
                    raise ValueError("A atualização perderia identificadores de fontes já publicadas")
                if old[pkg]["code"] == item["code"]:
                    if old[pkg] != item or modern[pkg] != ext:
                        raise ValueError("Metadados diferentes para o mesmo versionCode")
                    row.update(status="ready", version=item["code"])
                    continue
            certificate = key
            accepted[pkg] = data
            changes[pkg] = row
        except SigningError as error:
            row.update(status="signing", reason=str(error))
        except (ValueError, OSError, BadZipFile, KeyError, ET.ParseError, subprocess.CalledProcessError, TypeError) as error:
            row.update(status="artifact", reason=str(error))
    if not accepted:
        return
    for sub in ("apk", "jar", "icon"):
        (repo/sub).mkdir(exist_ok=True)
    for pkg, (item, ext, key, apk, jar, icons) in accepted.items():
        change = changes[pkg]
        proof = (json.loads((bundle/change["module"]/"official.json").read_text("utf-8"))
                 if change.get("method") == "official" else None)
        if change.get("method") or pkg in policies:
            distribution.save_release(repo, pkg, item["code"], [s["id"] for s in item["sources"]], proof,
                                      method=change.get("request", {}).get("method", policies.get(pkg, {}).get("method", "local")))
        legacy[pkg], modern[pkg] = item, ext
        shutil.copyfile(apk, repo / "apk" / item["apk"])
        shutil.copyfile(jar, repo / "jar" / ext.resources.jarUrl.rsplit("/", 1)[1])
        (repo/"icon"/(pkg+".png")).write_bytes(icons[0])
        if not (repo/REPOSITORY_ICON_FILE).exists():
            (repo/REPOSITORY_ICON_FILE).write_bytes(icons[1])
    if not index.signingKey:
        index.name, index.badgeLabel, index.signingKey = "Minhas Extensoes", "ME", certificate
        index.contact.website, index.iconUrl = REPOSITORY_WEBSITE, REPOSITORY_ICON_URL
        meta = {"index_v2": INDEX_V2_URL, "meta":{"name":index.name, "website":REPOSITORY_WEBSITE,
                                                 "signingKeyFingerprint":certificate}}
    del index.extensionList.extensions[:]
    index.extensionList.extensions.extend(modern[k] for k in sorted(modern))
    (repo/"index.min.json").write_text(json.dumps([legacy[k] for k in sorted(legacy)], ensure_ascii=False,
                                                  separators=(",", ":")), encoding="utf-8")
    (repo/"index.json").write_text(json_format.MessageToJson(index, preserving_proto_field_name=True), encoding="utf-8")
    (repo/"index.pb").write_bytes(gzip.compress(index.SerializeToString(deterministic=True), mtime=0))
    if not (repo/"repo.json").exists():
        (repo/"repo.json").write_text(json.dumps(meta, indent=2)+"\n", encoding="utf-8")
    verified, _, _ = catalogs(repo)
    if any(verified.get(pkg) != item for pkg, item in old.items() if pkg not in accepted):
        raise ValueError("Uma extensão fora da operação foi alterada")
    for row in rows:
        if row["status"] == "built" and row["package"] in accepted:
            row.update(status="ready", version=accepted[row["package"]][0]["code"])


if __name__ == "__main__":
    report = json.loads((BUNDLE/"build.json").read_text(encoding="utf-8"))
    if report["commit"] != os.environ["GITHUB_SHA"]:
        raise ValueError("Artefatos de outro commit")
    rows = report["modules"]
    publish_valid(rows, BUNDLE, REPO_DIR, os.environ.get("FRESH") == "true")
    save(rows, BUNDLE/"publication.json")
    if any(row.get("request") and row["status"] != "ready" for row in rows):
        summary(rows)
        raise ValueError("Distribuição individual recusada. Consulte o relatório de validação.")
    summary(rows)
