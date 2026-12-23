"""Build local extension imports for the TsukiMix loader shipped with Usagi 1.2."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import zipfile
from dataclasses import asdict
from pathlib import Path
from typing import BinaryIO

from auto_add_site import ROOT, available_themes, log, process_url, run_gradle, unique_urls

OUTPUT = ROOT / "build" / "usagi"
MAX_UPLOAD = 64 * 1024 * 1024
MODULE_PATH = re.compile(r"src/[a-zA-Z0-9_-]+/[a-zA-Z0-9_-]+")


def module_directory(module: str) -> Path:
    directory = ROOT / module
    if (
        not MODULE_PATH.fullmatch(module)
        or not directory.resolve().is_relative_to(ROOT / "src")
        or not (directory / "build.gradle.kts").is_file()
    ):
        raise ValueError("Selecione um módulo de extensão existente em src/<idioma>/<nome>.")
    return directory


def locate_aapt2() -> Path:
    command = shutil.which("aapt2")
    if command:
        return Path(command)

    sdk = Path(os.environ.get("ANDROID_HOME") or os.environ.get("ANDROID_SDK_ROOT") or "C:/Android")
    filename = "aapt2.exe" if os.name == "nt" else "aapt2"
    for tool in sorted(sdk.glob(f"build-tools/*/{filename}"), reverse=True):
        if tool.is_file():
            return tool
    raise ValueError("aapt2 indisponível. Configure o Android SDK com Android Build Tools.")


def inspect_apk(apk: Path, *, require_usagi_api: bool = True) -> dict:
    try:
        with zipfile.ZipFile(apk) as archive:
            with archive.open("AndroidManifest.xml") as manifest:
                if manifest.read(4) != b"\x03\x00\x08\x00":
                    raise ValueError("O APK precisa conter um AndroidManifest.xml binário.")
            with archive.open("classes.dex") as dex:
                if not dex.read(8).startswith(b"dex\n"):
                    raise ValueError("O APK contém um classes.dex inválido.")
    except (KeyError, zipfile.BadZipFile) as error:
        raise ValueError("O arquivo precisa conter um manifesto Android e classes.dex.") from error

    tool = locate_aapt2()
    badging = subprocess.run(
        [str(tool), "dump", "badging", str(apk)], capture_output=True, text=True, encoding="utf-8", errors="replace",
    )
    package = re.search(r"^package: name='([\w.]+)' versionCode='(\d+)' versionName='([^']+)'", badging.stdout, re.M)
    if badging.returncode or not package:
        raise ValueError("O aapt2 não conseguiu ler o pacote e a versão do APK.")

    tree = subprocess.run(
        [str(tool), "dump", "xmltree", str(apk), "--file", "AndroidManifest.xml"],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
    )
    entry = re.search(
        r'android:name\([^)]*\)="tachiyomi\.extension\.(?:class|factory)"[^\n]*\n'
        r'\s*A: [^\n]*android:value\([^)]*\)="([^"]+)"',
        tree.stdout,
    )
    lib_version = re.search(r'tachiyomix\.extensionLib"[^\n]*\n[^\n]*android:value\([^)]*\)=([0-9.]+)', tree.stdout)
    lib = lib_version[1] if lib_version else ".".join(package[3].split(".")[:2])
    if tree.returncode or not entry:
        raise ValueError("O manifesto não declara uma classe ou fábrica de extensão Mihon.")
    if require_usagi_api and lib not in {"1.4", "1.5", "1.6"}:
        raise ValueError(f"API de extensão {lib} incompatível com o TsukiMix do Usagi 1.2.")

    icons = {int(density): path for density, path in
             re.findall(r"^application-icon-(\d+):'([^']+)'", badging.stdout, re.M)}
    return {
        "package": package[1], "versionCode": package[2], "versionName": package[3],
        "entrypoint": entry[1], "extensionLib": lib, "iconPath": icons.get(320), "iconPaths": icons,
    }


def export_apk(apk: Path, destination: Path, module: Path | None = None) -> dict:
    info = inspect_apk(apk)
    info["sourceIds"] = []
    if module is not None:
        info["module"] = module.relative_to(ROOT).as_posix()
        for generated in sorted((module / "build/generated/ksp/release/kotlin").rglob("*.kt")):
            text = generated.read_text(encoding="utf-8")
            for source_id in re.findall(r"override val id: Long\s+get\(\)\s*=\s*([\d_]+)L", text):
                info["sourceIds"].append(source_id.replace("_", ""))

    destination.mkdir(parents=True, exist_ok=True)
    version_code = info["versionCode"]
    output = destination / f"{info['package']}-{version_code}-usagi.jar"
    with tempfile.NamedTemporaryFile(dir=destination, delete=False) as temporary:
        temp_path = Path(temporary.name)
    try:
        with zipfile.ZipFile(temp_path, "w") as archive:
            # TsukiMix extracts an embedded APK unchanged, keeping its manifest, DEX and resources.
            archive.write(apk, "extension.apk", compress_type=zipfile.ZIP_STORED)
        temp_path.replace(output)
    finally:
        temp_path.unlink(missing_ok=True)
    info["name"] = output.name
    info["path"] = str(output)
    if module is not None:
        source_file = module / "build/keiyoushi-source-info.json"
        if source_file.is_file():
            source = json.loads(source_file.read_text(encoding="utf-8"))
            source.update(sourcePath=info["module"], apkSha256=hashlib.sha256(apk.read_bytes()).hexdigest())
            output.with_suffix(".source.json").write_text(json.dumps(source, ensure_ascii=False), encoding="utf-8")
    log(f"JAR para o Usagi 1.2: {output}")
    return info


def export_module(module: str, destination: Path, *, rebuild: bool = True) -> dict:
    directory = module_directory(module)
    if rebuild and not run_gradle(directory.parent.name, directory.name, dry_run=False, lint=True):
        raise ValueError(f"Build ou lint falhou em {module}. Confira o log Gradle.")
    release = directory / "build/outputs/apk/release"
    metadata = json.loads((release / "output-metadata.json").read_text(encoding="utf-8"))
    elements = metadata["elements"]
    if len(elements) != 1:
        raise ValueError("A saída do build não contém um APK de extensão único.")
    name = elements[0]["outputFile"]
    if Path(name).name != name or not name.endswith(".apk"):
        raise ValueError("Nome de APK inesperado na saída do Gradle.")
    return export_apk(release / name, destination, directory)


def export_urls(urls: list[str], language: str, nsfw: str, destination: Path, result: dict, *, name="", slug="") -> None:
    themes = available_themes()
    artifacts = {}
    outcomes = result.setdefault("outcomes", [])
    result["received"] = len(urls)
    for url in unique_urls(urls):
        site = process_url(url, language, nsfw, False, themes, register=False, lint=True, name=name, slug=slug)
        try:
            if site.built and site.module:
                artifacts[site.module] = export_module(site.module, destination, rebuild=False)
                site.stage = "validação"
            elif site.error:
                raise ValueError(site.error)
            else:
                result["manual"].append(f"{url} — revisão manual do parser em scripts/last_custom_site.txt.")
        except (OSError, ValueError) as error:
            if not site.category:
                site.stage = "validação"
                site.fail("incompatibilidade_usagi", str(error))
            result["errors"].append(f"{url} — {error}")
        outcome = asdict(site)
        if site.module in artifacts and not site.category:
            outcome.update(artifact=artifacts[site.module]["path"], validated=True)
        outcomes.append(outcome)
    result["artifacts"].extend(artifacts.values())


def export_archive(filename: str, contents: BinaryIO, destination: Path) -> dict:
    with tempfile.TemporaryDirectory() as folder:
        apk = Path(folder) / "extension.apk"
        if filename.lower().endswith(".apk"):
            with apk.open("wb") as target:
                shutil.copyfileobj(contents, target)
        else:
            try:
                with zipfile.ZipFile(contents) as archive:
                    names = archive.namelist()
                    if "classes.dex" in names and "AndroidManifest.xml" in names:
                        contents.seek(0)
                        with apk.open("wb") as target:
                            shutil.copyfileobj(contents, target)
                    else:
                        candidates = [
                            entry for entry in archive.infolist()
                            if not entry.is_dir() and entry.filename.lower().endswith(".apk")
                        ]
                        if len(candidates) != 1 or candidates[0].file_size > MAX_UPLOAD:
                            raise ValueError(
                                "Envie o APK correspondente ou selecione o módulo com código-fonte. "
                                "Este JAR sozinho não fornece um APK com manifesto Android e DEX."
                            )
                        with archive.open(candidates[0]) as source, apk.open("wb") as target:
                            shutil.copyfileobj(source, target)
            except zipfile.BadZipFile as error:
                raise ValueError("JAR inválido. Envie o APK correspondente ou o módulo com código-fonte.") from error
        return export_apk(apk, destination)
