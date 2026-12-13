"""Select affected registered sources and collect only successful release outputs."""
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
import distribution
from mihon_modules import MODULE, module_roots, package, records

ROOT = Path(__file__).resolve().parents[2]
BUNDLE = ROOT / "mihon-build"
REPORT = BUNDLE / "build.json"


def plan(root, listing, catalog, changed, requested=(), added=(), policies=None):
    rows, seen = [], set()
    requested = set(requested)
    general = any(p.startswith(("gradle/", "core/", "compiler/", "lint-rules/", "common/")) or
                  p in ("settings.gradle.kts", "build.gradle.kts", "gradle.properties") for p in changed)
    for module in records(listing):
        row = {"module": module}
        rows.append(row)
        if not MODULE.fullmatch(module):
            row.update(status="invalid", reason="Caminho de módulo inválido")
        elif module in seen:
            row.update(status="duplicate", reason="Registro duplicado")
        else:
            seen.add(module)
            try:
                roots = module_roots(root, module)
                pkg = package(root, module)
            except ValueError as error:
                row.update(status="missing", reason=str(error))
                continue
            affected = general or any(p.startswith(d + "/") for d in roots for p in changed)
            selected = module in requested if requested else affected or pkg not in catalog or module in added
            if distribution.protected((policies or {}).get(pkg, {})):
                row.update(status="protected", package=pkg, reason="Importação oficial ou remoção protegida.")
                continue
            row.update(status="selected" if selected else "unchanged", package=pkg)
    for extra in sorted(requested - seen):
        rows.append({"module": extra, "status": "invalid", "reason": "Módulo solicitado fora da lista ativa"})
    return rows


def save(rows, path=REPORT):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"commit": os.environ.get("GITHUB_SHA"), "modules": rows},
                               ensure_ascii=False, indent=2), encoding="utf-8")


def output(key, value):
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as stream:
        print(f"{key}={value}", file=stream)


def prepare():
    def git(*args):
        return subprocess.check_output(["git", *args], cwd=ROOT, text=True)
    repo = subprocess.run(["git", "ls-remote", "--exit-code", "--heads", "origin", "repo"], capture_output=True)
    policies = {}
    if repo.returncode == 0:
        git("fetch", "--no-tags", "--depth=1", "origin", "refs/heads/repo")
        current = json.loads(git("show", "FETCH_HEAD:index.min.json"))
        catalog = {item["pkg"] for item in current}
        if git("ls-tree", "--name-only", "FETCH_HEAD", "--", distribution.FILE).strip():
            policies = json.loads(git("show", "FETCH_HEAD:"+distribution.FILE))
    elif repo.returncode == 2:
        catalog = set()
    else:
        raise RuntimeError("Falha ao consultar a branch de distribuição.")
    listing = (ROOT / "personal-extensions.txt").read_text(encoding="utf-8")
    changed, added = [], set()
    before = os.getenv("BEFORE", "")
    if before and before.strip("0"):
        git("fetch", "--no-tags", "--depth=1", "origin", before)
        changed = git("diff", "--name-only", before, "HEAD").splitlines()
        old = git("ls-tree", "--name-only", before, "--", "personal-extensions.txt")
        previous = git("show", before + ":personal-extensions.txt") if old.strip() else ""
        added = set(records(listing)) - set(records(previous))
    explicit = os.getenv("DISTRIBUTE")
    if explicit:
        request = json.loads(explicit)
        if repo.returncode or request["base"] != git("rev-parse", "FETCH_HEAD").strip():
            raise ValueError("O catálogo mudou. Revise a distribuição novamente.")
        pkg, module = request["package"], request["module"]
        if not MODULE.fullmatch(module) or not re.fullmatch(r"eu\.kanade\.tachiyomi\.extension\.[\w.]+", pkg):
            raise ValueError("Identidade inválida.")
        method = request["method"]
        if method not in {"official", "custom"}:
            raise ValueError("Método inválido.")
        old = next((r for r in current if r["pkg"] == pkg), None)
        if old and (old["code"] >= request["code"] or sorted(str(s["id"]) for s in old["sources"]) != request["ids"]):
            raise ValueError("Versão já publicada, regressão ou mudança de ID.")
        distribution.guard(policies.get(pkg), request["code"], request["ids"], method=method, authorize=True)
        if method == "custom" and (module not in records(listing) or package(ROOT, module) != pkg):
            raise ValueError("Módulo de origem não identificado.")
        rows = [dict(module=module, package=pkg, status="selected", request=request)]
    else:
        rows = plan(ROOT, listing, catalog, changed, os.getenv("REQUESTED", "").split(), added, policies)
    save(rows)
    output("selected", str(any(r["status"] == "selected" for r in rows)).lower())


def gradle(module):
    prefix = ":" + module.replace("/", ":") + ":"
    proc = subprocess.Popen(["./gradlew", "--console=plain", prefix+"assembleRelease", prefix+"lintRelease"],
                            cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="replace")
    detail, task = "", ""
    for line in proc.stdout:
        print(line, end="", flush=True)
        if "Execution failed for task '" in line or (line.startswith("> Task ") and " FAILED" in line):
            task = line.strip()
        if line.startswith("> ") and not line.startswith("> Task ") and not detail:
            detail = line.strip()[:350]
    if not proc.wait():
        return "built", ""
    status = "lint" if "lint" in task.lower() else "signing" if "sign" in (task+" "+detail).lower() else "compile"
    return status, " ".join(filter(None, (task, detail))) or "Gradle terminou com erro. Consulte o log da execução."


def build_one(row):
    module = row["module"]
    build = ROOT / module / "build"
    if build.exists():
        shutil.rmtree(build)  # The runner checkout is disposable. Never pick an earlier output.
    status, reason = gradle(module)
    if status != "built":
        row.update(status=status, reason=reason)
        return
    try:
        apk, = (build / "outputs/apk/release").glob("*.apk")
        jar, = (build / "outputs/jar/release").glob("*.jar")
        dest = BUNDLE / module
        dest.mkdir(parents=True)
        for file in (apk, jar, build/"keiyoushi-source-info.json", apk.parent/"output-metadata.json"):
            shutil.copyfile(file, dest/file.name)
        row.update(status="built", method=row.get("request", {}).get("method", "local"))
    except (ValueError, OSError) as error:
        row.update(status="artifact", reason="Saída de release incompleta: " + str(error))


def summary(rows):
    with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as stream:
        for row in rows:
            print(f"* {json.dumps(row['module'], ensure_ascii=True)} — {row['status']} {row.get('reason','')}", file=stream)


def prepare_official():
    import official_release as official
    row, = json.loads(REPORT.read_text("utf-8"))["modules"]
    request = row["request"]
    item = official.catalog()[row["package"]]
    official.check(item, row["package"], request["ids"])
    if (official.module_for(item) != row["module"] or item["code"] != request["code"]
            or official.identity(item) != request["identity"]):
        raise ValueError("Release alterada desde a revisão.")
    proof = official.download(item, BUNDLE / row["module"])
    if proof["hashes"] != request["hashes"] or proof["source"] != request["source"]:
        raise ValueError("Origem ou artefatos diferentes dos aprovados.")


def sign_official(row):
    import official_release as official
    directory = BUNDLE / row["module"]
    proof = json.loads((directory/"official.json").read_text("utf-8"))
    official.sign(directory, proof["entry"], ROOT / "signingkey.jks", official.PERSONAL)
    row.update(status="built", method="official")


def build():
    rows = json.loads(REPORT.read_text(encoding="utf-8"))["modules"]
    for row in rows:
        if row["status"] == "selected":
            if row.get("request", {}).get("method") == "official":
                sign_official(row)
            else:
                build_one(row)
            save(rows)
    summary(rows)
    output("built", str(any(r["status"] == "built" for r in rows)).lower())


if __name__ == "__main__":
    {"plan": prepare, "build": build, "official": prepare_official}[sys.argv[1]]()
