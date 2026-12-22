#!/usr/bin/env python3
"""Local Web panel for deterministic URL-driven extension builds."""

from __future__ import annotations

import argparse
import errno
import html
import io
import json
import shutil
import subprocess
import sys
import threading
import urllib.parse
import uuid
import webbrowser
import zipfile
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import mihon_actions
import mihon_git
import site_pending as pending
from auto_add_site import LANG_SOURCES, available_themes, process_url, register_module
from usagi_extensions import MAX_UPLOAD, OUTPUT, export_archive, export_module, export_urls
from usagi_publish import (
    automatic, local_jar, publication_status, publish, resume_catalog, save_existing_jar, set_automatic,
)

ROOT = Path(__file__).resolve().parents[1]
LIST_FILE = ROOT / "personal-extensions.txt"
HOST = "127.0.0.1"
PORT = 8080
JOB_LOCK = threading.Lock()
JOBS: dict[str, "Job"] = {}
LATEST_JOB: str | None = None
MAX_FORM_SIZE = 128 * 1024


@dataclass
class Job:
    id: str
    logs: list[str] = field(default_factory=list)
    running: bool = True
    returncode: int | None = None
    result: dict = field(default_factory=dict)

    def log(self, message: str) -> None:
        self.logs.append(message)
        print(message, flush=True)


def modules() -> list[str]:
    if not LIST_FILE.exists():
        return []
    return [line.strip() for line in LIST_FILE.read_text(encoding="utf-8").splitlines() if line.strip().startswith("src/")]


def json_bytes(value) -> bytes:
    return json.dumps(value, ensure_ascii=False).encode("utf-8")


def run_process(job: Job, command: list[str]) -> int:
    job.log("$ " + " ".join(command))
    process = subprocess.Popen(
        command,
        cwd=ROOT,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        bufsize=1,
    )
    assert process.stdout is not None
    for line in process.stdout:
        job.log(line.rstrip())
    return process.wait()


def mihon_apk(outcome: dict) -> dict:
    module = ROOT / outcome["module"]
    if not module.resolve().is_relative_to(ROOT / "src") or not (module / "build.gradle.kts").is_file():
        raise ValueError("Módulo Mihon inválido.")
    release = module / "build/outputs/apk/release"
    metadata = json.loads((release / "output-metadata.json").read_text(encoding="utf-8"))
    item, = metadata["elements"]
    file = release / item["outputFile"]
    if file.parent != release:
        raise ValueError("Caminho inesperado no resultado do Gradle.")
    with zipfile.ZipFile(file) as apk:
        if not {"AndroidManifest.xml", "classes.dex"}.issubset(apk.namelist()) or apk.testzip() is not None:
            raise ValueError("APK inválido.")
    return {"validated": True, "artifact": str(file), "package": metadata["applicationId"], "version": item["versionCode"]}


def fail_outcome(outcome: dict, stage: str, category: str, message: str) -> None:
    outcome.update(stage=stage, category=category, error=message)


REMOTE_FIELDS = ("package", "version", "commit", "sourcePushed", "runId", "runUrl", "remoteStatus",
                 "remoteModule", "remoteRetries", "retryAction", "partial")


def push_mihon(job, outcomes: list[dict]) -> None:
    if not outcomes:
        return
    try:
        mihon_git.destination(ROOT)
        upstream = mihon_actions.head()
        local = mihon_git.git(ROOT, "rev-parse", "HEAD")
        if upstream != local and not all(o.get("commit") == local for o in outcomes):
            raise ValueError("A main local e a remota divergem. Revise os commits antes de enviar.")
        sha = mihon_git.prepare(ROOT, [outcome["module"] for outcome in outcomes])
        for outcome in outcomes:
            outcome.update(commit=sha, stage="publicação", category="publicação", message="Commit preparado.")
            pending.record("mihon", outcome, {k:outcome[k] for k in REMOTE_FIELDS if k in outcome}, checkpoint=True)
        job.log("Commit verificado: " + sha)
        mihon_git.git(ROOT, "push", "origin", sha + ":refs/heads/main")
    except (ValueError, OSError, subprocess.SubprocessError) as error:
        for outcome in outcomes:
            fail_outcome(outcome, "publicação", "publicação", str(error))
        return
    for outcome in outcomes:
        outcome.update(sourcePushed=True, stage="catálogo", category="acompanhamento", message="Push realizado.")
        pending.record("mihon", outcome, {k:outcome[k] for k in REMOTE_FIELDS if k in outcome}, checkpoint=True)
    job.log("Push realizado. Acompanhando o GitHub Actions.")
    mihon_actions.monitor(outcomes, job.log, retry=sha == upstream)


def refresh_mihon_catalog(outcomes):
    mihon_actions.monitor(outcomes, print)


def finish_outcomes(platform: str, job: Job, options: dict) -> None:
    outcomes = job.result.get("outcomes", [])
    counts: dict[str, int] = {}
    for outcome in outcomes:
        category = outcome.get("category")
        if category:
            counts[category] = counts.get(category, 0) + 1
            job.log(f"Pendente — {outcome.get('url') or outcome.get('module') or outcome.get('name')}: "
                    f"{outcome.get('error') or outcome.get('message') or category}")
        resume = {**options, **outcome.get("options", {}),
                  **{k: outcome[k] for k in REMOTE_FIELDS if k in outcome}}
        pending.record(platform, outcome, resume, identifier=outcome.get("recordId", ""))
    job.result.update(
        pending=sum(counts.values()), categories=counts,
        summary={key: sum(bool(outcome.get(key)) for outcome in outcomes)
                 for key in ("existing", "created", "built", "validated", "published")},
    )
    stats = job.result["summary"]
    job.log(f"Recebidos: {job.result.get('received', len(outcomes))} | Existentes: {stats['existing']} | "
            f"Criados: {stats['created']} | Compilados: {stats['built']} | Validados: {stats['validated']} | "
            f"Publicados: {stats['published']} | Pendentes: {job.result['pending']}")
    if any(k != 'acompanhamento' for k in counts):
        job.returncode = 1


def execute_job(job: Job, urls: str, language: str, nsfw: str, auto_push: bool, *, name="", slug="") -> None:
    try:
        command = [
            sys.executable, "-X", "utf8", str(ROOT / "scripts" / "auto_add_site.py"),
            "--url", urls, "--lang", language, "--nsfw", nsfw, "--lint", "--defer-register",
        ]
        if name:
            command.extend(("--name", name))
        if slug:
            command.extend(("--slug", slug))
        process = subprocess.Popen(
            command,
            cwd=ROOT,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
        )
        assert process.stdout is not None
        for line in process.stdout:
            job.log(line.rstrip())
            if line.startswith("AUTO_ADD_RESULT="):
                job.result = json.loads(line.removeprefix("AUTO_ADD_RESULT="))
        code = process.wait()
        job.returncode = code

        outcomes = job.result.get("outcomes", [])
        for outcome in outcomes:
            if outcome.get("built"):
                try:
                    outcome.update(mihon_apk(outcome))
                    outcome["changed"] = register_module(outcome["module"], dry_run=False) or outcome["changed"]
                except (OSError, ValueError, KeyError, zipfile.BadZipFile) as error:
                    fail_outcome(outcome, "validação", "validação", str(error))
        job.result["changedModules"] = [outcome["module"] for outcome in outcomes
                                        if outcome.get("changed") and not outcome.get("category")]
        job.result["changed"] = bool(job.result["changedModules"])
        if auto_push:
            push_mihon(job, [o for o in outcomes if o.get("validated") and not o.get("category")])
        elif not job.result.get("changed"):
            job.log("Nenhuma alteração para commit")
        elif not auto_push:
            job.log("Commit/push automático desativado")
        else:
            job.log("Push não executado porque houve erro no motor")
    except Exception as error:
        job.log(f"ERRO: {error}")
        job.returncode = 1
    finally:
        try:
            finish_outcomes("mihon", job, {"language": language, "nsfw": nsfw, "auto": auto_push, "name": name, "slug": slug})
        except (OSError, ValueError) as error:
            job.log(f"Erro ao salvar as pendências: {error}")
            job.returncode = 1
        job.running = False


def usagi_publication_outcome(outcome: dict, state: dict) -> None:
    if state.get("error"):
        stage = "catálogo" if state.get("published") else "publicação" if state.get("validated") else "validação"
        fail_outcome(outcome, stage, stage, state["error"])
    else:
        outcome.update(stage="catálogo", category="", error=None, published=state.get("available", False))


def execute_usagi(job: Job, *, urls=(), language="auto", nsfw="auto", module="", upload=None, name="", slug="") -> None:
    result = {"artifacts": [], "manual": [], "errors": [], "outcomes": []}
    job.result = result
    destination = OUTPUT / job.id
    auto_publish = False
    try:
        auto_publish = automatic()
        if module:
            result["artifacts"].append(export_module(module, destination))
        elif upload:
            name, data = upload
            result["artifacts"].append(export_archive(name, io.BytesIO(data), destination))
        else:
            export_urls(urls, language, nsfw, destination, result, name=name, slug=slug)
        if not urls:
            for artifact in result["artifacts"]:
                result["outcomes"].append({"artifact": artifact["path"], "module": module,
                                           "name": artifact["name"], "validated": True,
                                           "built": bool(module), "existing": bool(module)})
        if auto_publish:
            for artifact in result["artifacts"]:
                state = publish(Path(artifact["path"]), job.log)
                artifact["publication"] = state
                outcome = next(row for row in result["outcomes"] if row.get("artifact") == artifact["path"])
                usagi_publication_outcome(outcome, state)
                if state.get("error"):
                    result["errors"].append(state["error"])
    except Exception as error:
        result["errors"].append(str(error))
        if not result["outcomes"]:
            outcome = {"module": module, "name": upload[0] if upload else module}
            if upload and not module:
                saved = destination / "original-upload"
                saved.mkdir(parents=True, exist_ok=True)
                path = saved / ("entrada.apk" if upload[0].lower().endswith(".apk") else "entrada.jar")
                path.write_bytes(upload[1])
                outcome["artifact"] = str(path)
            fail_outcome(outcome, "validação", "incompatibilidade_usagi", str(error))
            result["outcomes"].append(outcome)
    finally:
        for message in [*result["manual"], *result["errors"]]:
            job.log(message)
        job.returncode = 0 if result["artifacts"] and not result["errors"] else 1
        try:
            finish_outcomes("usagi", job, {"language": language, "nsfw": nsfw, "auto": auto_publish, "name": name, "slug": slug})
        except (OSError, ValueError) as error:
            job.log(f"Erro ao salvar as pendências: {error}")
            job.returncode = 1
        job.running = False


def execute_usagi_publication(job: Job, *, identifier="", upload=None) -> None:
    result = {"artifacts": [], "manual": [], "errors": [], "outcomes": []}
    job.result = result
    try:
        if upload:
            name, data = upload
            jar = save_existing_jar(data, name, OUTPUT / job.id)
        else:
            jar = local_jar(identifier)
        state = publish(jar, job.log)
        result["artifacts"].append({"name": jar.name, "path": str(jar), "sourceIds": [], "publication": state})
        outcome = {"name": jar.name, "artifact": str(jar), "validated": state.get("validated", False)}
        usagi_publication_outcome(outcome, state)
        result["outcomes"].append(outcome)
        if state.get("error"):
            result["errors"].append(state["error"])
    except Exception as error:
        result["errors"].append(str(error))
        job.log(str(error))
    finally:
        job.returncode = int(bool(result["errors"]))
        try:
            finish_outcomes("usagi", job, {"auto": True})
        except (OSError, ValueError) as error:
            job.log(f"Erro ao salvar as pendências: {error}")
            job.returncode = 1
        job.running = False


def retry_site(job: Job, platform: str, row: dict, overrides: dict) -> dict:
    options = {**row["options"], **overrides}
    url = options.get("url") or row["url"]
    language = options.get("language", "auto")
    nsfw = options.get("nsfw", "auto")
    outcome = {**row, "url": url, "recordId": row["id"], "category": "", "error": None, "options": {}}
    stage = row["stage"]
    artifact = Path(row.get("artifact") or ".")
    edited_url = "url" in overrides and url != row["url"]

    if platform == "mihon":
        outcome.update({k:options[k] for k in REMOTE_FIELDS if k in options})
        if stage == "catálogo" and options.get("sourcePushed") and not edited_url:
            mihon_actions.monitor([outcome], job.log, retry=True)
            return outcome

    if not edited_url and stage in ("catálogo", "publicação") and artifact.is_file():
        if platform == "usagi":
            jar = local_jar(artifact.relative_to(OUTPUT).as_posix())
            state = resume_catalog(jar) if stage == "catálogo" else publish(jar, job.log)
            usagi_publication_outcome(outcome, state)
            outcome["generatedArtifact"] = {"name": jar.name, "path": str(jar), "sourceIds": [], "publication": state}
        else:
            validated = mihon_apk(outcome)
            if options.get("version") is not None and validated["version"] != options["version"]:
                raise ValueError("A versão compilada mudou. Revise a fonte antes de publicar a nova versão.")
            outcome.update(validated)
            if stage == "catálogo":
                refresh_mihon_catalog([outcome])
            else:
                push_mihon(job, [outcome])
        return outcome

    module = row.get("module", "")
    candidate = ROOT / module / "build.gradle.kts"
    resume_module = module if (
        not edited_url and stage in ("compilação", "lint", "assinatura", "validação")
        and candidate.is_file() and candidate.resolve().is_relative_to(ROOT / "src")
    ) else ""
    if url:
        result = process_url(
            url, language, nsfw, False, available_themes(), register=False, lint=True,
            name=options.get("name", ""), slug=options.get("slug", ""), module=resume_module,
        )
        outcome.update(asdict(result))
        if not result.built or result.category:
            return outcome
        module = result.module
    elif not resume_module and not artifact.is_file():
        return {**outcome, "category": "retomada", "error": "Informe uma URL ou disponibilize o arquivo original."}

    if platform == "mihon":
        outcome.update(mihon_apk(outcome))
        outcome["changed"] = register_module(outcome["module"], dry_run=False) or outcome.get("changed", False)
        if options.get("sourcePushed") and stage == "catálogo" and not edited_url:
            refresh_mihon_catalog([outcome])
        elif options.get("auto") and (outcome.get("changed") or stage in ("publicação", "catálogo")):
            push_mihon(job, [outcome])
    else:
        destination = OUTPUT / uuid.uuid4().hex
        if module:
            generated = export_module(module, destination, rebuild=not url)
        else:
            original = artifact.resolve()
            if not original.is_relative_to(OUTPUT.resolve()):
                raise ValueError("O arquivo original está fora da pasta do Usagi.")
            with original.open("rb") as source:
                generated = export_archive(original.name, source, destination)
        outcome.update(artifact=generated["path"], validated=True, stage="validação")
        if options.get("auto"):
            state = publish(Path(generated["path"]), job.log)
            usagi_publication_outcome(outcome, state)
            generated["publication"] = state
        outcome["generatedArtifact"] = generated
    return outcome


def retry_batch(job: Job, platform: str, rows: list[dict], edit: dict) -> None:
    job.result = {"outcomes": [], "artifacts": [], "manual": [], "errors": [], "received": len(rows)}
    try:
        for row in rows:
            try:
                outcome = retry_site(job, platform, row, edit if len(rows) == 1 else {})
            except (OSError, ValueError, KeyError, zipfile.BadZipFile, subprocess.SubprocessError) as error:
                outcome = {**row, "recordId": row["id"], "error": str(error)}
            outcome["options"] = {**row["options"], **{k: v for k, v in edit.items() if k != "url"}}
            generated = outcome.pop("generatedArtifact", None)
            if generated:
                job.result["artifacts"].append(generated)
            job.result["outcomes"].append(outcome)
        job.returncode = 0
        finish_outcomes(platform, job, {})
    except (OSError, ValueError) as error:
        job.log(f"Erro ao salvar as pendências: {error}")
        job.returncode = 1
    finally:
        job.running = False


def new_job(target: str, task: Callable[[Job], None]) -> Job | None:
    global LATEST_JOB
    with JOB_LOCK:
        if any(job.running for job in JOBS.values()):
            return None
        job = Job(uuid.uuid4().hex)
        JOBS[job.id] = job
        if target == "mihon":
            LATEST_JOB = job.id
    thread = threading.Thread(target=task, args=(job,), daemon=True)
    thread.start()
    return job


def home_page() -> str:
    items = "".join(
        f'<li><code>{html.escape(module)}</code><button class="remove" data-remove="{html.escape(module)}">Remover</button></li>'
        for module in modules()
    ) or "<li>Nenhuma extensão ativa</li>"
    options = "".join(f'<option value="{html.escape(module)}"></option>' for module in modules())
    return PAGE.replace("__MODULES__", items).replace("__MODULE_OPTIONS__", options).replace(
        "__MIHON_PENDING__", pending_panel("mihon"),
    ).replace("__USAGI_PENDING__", pending_panel("usagi"))


def pending_panel(platform: str) -> str:
    return f'''<section class="card pending-panel" id="{platform}-pending" data-platform="{platform}">
<h2>Pendências <span data-total></span></h2>
<div class="row">
<label>Pesquisar <input type="search" data-search placeholder="Nome ou URL"></label>
<label>Tipo <select data-filter><option value="">Todos os tipos</option></select></label>
</div>
<div class="pending-actions">
<button class="secondary" type="button" data-action="select">Selecionar todos os resultados</button>
<button class="secondary" type="button" data-action="copy">Copiar selecionados</button>
<button class="secondary" type="button" data-action="selected">Exportar selecionados</button>
<button class="secondary" type="button" data-action="all">Exportar todos</button>
<button class="secondary" type="button" data-action="report">Relatório JSON</button>
<button class="secondary" type="button" data-action="retry">Reprocessar selecionados</button>
<button class="secondary" type="button" data-action="retry-all">Reprocessar todos</button>
<button class="secondary" type="button" data-action="clear">Limpar pendências</button>
</div>
<p data-message role="status"></p><ul data-rows></ul>
<details><summary>Resolvidas</summary><ul data-resolved></ul></details>
</section>'''


PAGE = r'''<!doctype html>
<html lang="pt-BR">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Gerador de extensões</title>
<style>
:root{color-scheme:dark;--bg:#0b1020;--panel:#141b2d;--muted:#91a0bb;--accent:#8b7cf6;--green:#37d39a;--border:#293550}
*{box-sizing:border-box}body{margin:0;background:radial-gradient(circle at top left,#1a2040,var(--bg) 55%);color:#eef3ff;font:15px/1.5 system-ui,Segoe UI,sans-serif;min-height:100vh}
main{max-width:1100px;margin:auto;padding:28px 16px 48px}h1{margin:0 0 6px;font-size:clamp(26px,4vw,38px)}p{color:var(--muted)}.grid{display:grid;grid-template-columns:1.25fr .75fr;gap:18px}.card{background:linear-gradient(145deg,#172036,var(--panel));border:1px solid var(--border);border-radius:18px;padding:20px;margin-top:18px;box-shadow:0 16px 45px #0005}
label{display:block;margin:14px 0 6px;font-weight:650}textarea{width:100%;min-height:145px;resize:vertical;background:#0b1220;color:#fff;border:1px solid var(--border);border-radius:12px;padding:13px;font:14px/1.5 ui-monospace,monospace}select{background:#0b1220;color:#fff;border:1px solid var(--border);border-radius:10px;padding:10px;width:100%}.row{display:grid;grid-template-columns:1fr 1fr;gap:12px}.check{display:flex;gap:9px;align-items:center;margin:16px 0;color:var(--muted)}input[type=checkbox]{width:18px;height:18px;accent-color:var(--accent)}button.primary{width:100%;border:0;border-radius:12px;padding:13px;background:linear-gradient(110deg,var(--accent),#5b9cf8);color:white;font-weight:750;font-size:16px;cursor:pointer}button.primary:disabled{opacity:.5;cursor:wait}.hint{font-size:12px;color:var(--muted)}ul{list-style:none;padding:0;margin:0}li{display:flex;align-items:center;justify-content:space-between;gap:8px;border-bottom:1px solid var(--border);padding:9px 0}code{font-size:12px;color:#c8d6f5;word-break:break-all}.remove{border:1px solid #653e55;background:#351d2b;color:#ff9db5;border-radius:8px;padding:5px 8px;cursor:pointer;font-size:11px}@media(max-width:780px){.grid{grid-template-columns:1fr}.row{grid-template-columns:1fr}main{padding-top:14px}}
.tabs{display:flex;gap:8px;margin-top:18px}.tabs button,.secondary{background:#22304a;color:#eef3ff;border:1px solid var(--border);border-radius:9px;padding:8px 15px;font:inherit;cursor:pointer}
.tabs button[aria-pressed=true]{background:var(--accent);color:#080d20;font-weight:700}.tab-panel[hidden]{display:none}
.log{background:#070b14;border:1px solid #1c2941;border-radius:12px;height:340px;overflow:auto;padding:13px;white-space:pre-wrap;font:12px/1.55 ui-monospace,monospace;color:#b9c9e8}
.status{display:inline-block;border-radius:99px;padding:4px 10px;background:#22304a;color:var(--green);font-size:12px}
input[type=text]{background:#0b1220;color:#fff;border:1px solid var(--border);border-radius:10px;padding:10px;width:100%}input[type=file]{max-width:100%}
.usagi-form{margin:0;padding:0;border:0;min-width:0}.usagi-form button{margin-top:10px}.usagi-form hr{border:0;border-top:1px solid var(--border);margin:22px 0}
#usagi-results li{display:block;overflow-wrap:anywhere}#usagi-results a{color:#b0c9ff}#usagi-results code{display:block;margin-top:4px}
.pending-actions{display:flex;gap:8px;flex-wrap:wrap;margin-top:12px}
.pending-panel input[type=search]{width:100%;padding:10px;background:#0b1220;color:#eef3ff;border:1px solid var(--border);border-radius:10px}
.pending-panel li{gap:10px;flex-wrap:wrap;overflow-wrap:anywhere}.pending-panel li>div{flex:1;min-width:180px}
.pending-panel small{display:block;color:var(--muted)}.pending-panel li label{margin:0}
</style>
</head>
<body><main>
<h1>Gerador de extensões</h1>
<nav class="tabs" aria-label="Aplicativo de destino">
<button type="button" id="mihon-tab" aria-pressed="true" aria-controls="mihon-panel">Mihon</button>
<button type="button" id="usagi-tab" aria-pressed="false" aria-controls="usagi-panel">Usagi</button>
</nav>
<section id="mihon-panel" class="tab-panel" aria-labelledby="mihon-tab">
<div class="grid"><section>
<div class="card">
<label for="urls">URLs dos sites (uma por linha ou separadas por vírgula)</label>
<textarea id="urls" placeholder="https://exemplo.com&#10;https://outro-site.org"></textarea>
<div class="row"><div><label for="language">Idioma</label><select id="language"><option value="auto">Automático</option><option value="pt-BR">pt-BR</option><option value="en">en</option><option value="es">es</option><option value="ja">ja</option></select></div>
<div><label for="nsfw">NSFW</label><select id="nsfw"><option value="auto">Automático</option><option value="false">Não</option><option value="true">Sim</option></select></div></div>
<label class="check"><input id="push" type="checkbox"> Fazer git add, commit e push após compilar</label>
<details><summary>Nome e slug de uma nova fonte</summary>
<div class="row"><label>Nome <input id="mihon-name" type="text" maxlength="160"></label>
<label>Slug <input id="mihon-slug" type="text" maxlength="65" pattern="[a-z][a-z0-9]*"></label></div>
</details>
<button id="start" class="primary">Adicionar e compilar</button>
<p class="hint">Sites sem tema suportado recebem diagnóstico em scripts/last_custom_site.txt e não entram na lista.</p>
</div>
<div class="card"><span id="status" class="status" aria-live="polite">Ocioso</span><h2>Logs em tempo real</h2><div id="logs" class="log"></div></div>
</section><aside><div class="card"><h2>Extensões ativas</h2><ul id="modules">__MODULES__</ul><p class="hint">Remover exclui apenas o registro da lista, não o código-fonte.</p></div></aside></div>
__MIHON_PENDING__
</section>
<section id="usagi-panel" class="tab-panel" aria-labelledby="usagi-tab" hidden>
<div class="grid"><div class="card">
<p>Gere um JAR para importar no gerenciador de plugins do Usagi 1.2. O módulo compilado conserva o pacote e os IDs de fonte.</p>
<fieldset id="usagi-actions" class="usagi-form" aria-label="Origem da extensão">
<label for="usagi-urls">URLs dos sites</label>
<textarea id="usagi-urls" placeholder="https://exemplo.com" aria-describedby="usagi-url-help"></textarea>
<p id="usagi-url-help" class="hint">Uma por linha ou separadas por vírgula. Sites sem tema disponível exigem implementação manual.</p>
<div class="row"><div><label for="usagi-language">Idioma</label><select id="usagi-language"><option value="auto">Automático</option><option value="pt-BR">pt-BR</option><option value="en">en</option><option value="es">es</option><option value="ja">ja</option></select></div>
<div><label for="usagi-nsfw">NSFW</label><select id="usagi-nsfw"><option value="auto">Automático</option><option value="false">Não</option><option value="true">Sim</option></select></div></div>
<details><summary>Nome e slug de uma nova fonte</summary>
<div class="row"><label>Nome <input id="usagi-name" type="text" maxlength="160"></label>
<label>Slug <input id="usagi-slug" type="text" maxlength="65" pattern="[a-z][a-z0-9]*"></label></div>
</details>
<button id="usagi-build" class="primary" type="button">Gerar por URL</button>
<hr>
<label for="usagi-module">Módulo Mihon existente</label>
<input type="text" id="usagi-module" list="usagi-modules" placeholder="src/en/hiperdex">
<datalist id="usagi-modules">__MODULE_OPTIONS__</datalist>
<button id="usagi-adapt" class="secondary" type="button">Compilar e adaptar módulo</button>
<hr>
<label for="usagi-file">APK ou JAR existente</label>
<input type="file" id="usagi-file" accept=".apk,.jar">
<button id="usagi-import" class="secondary" type="button">Adaptar arquivo</button>
</fieldset>
</div><div>
<div class="card"><span id="usagi-status" class="status" aria-live="polite">Ocioso</span><h2>Logs em tempo real</h2><div id="usagi-logs" class="log"></div></div>
<div class="card" id="usagi-output" hidden><h2>Resultados</h2><ul id="usagi-results"></ul></div>
<div class="card">
<h2>Publicação no GitHub</h2>
<p id="usagi-auth" role="status">Consultando acesso ao GitHub…</p>
<p><a id="usagi-repository" href="https://github.com/code-by-alef/extensoes_usagi">Repositório Usagi</a></p>
<label for="usagi-catalog">URL do catálogo</label>
<input id="usagi-catalog" type="text" readonly>
<button id="usagi-copy-catalog" class="secondary" type="button">Copiar URL do catálogo</button>
<label class="check"><input id="usagi-auto" type="checkbox" disabled> Publicar automaticamente após gerar o JAR</label>
<fieldset id="usagi-publication-actions" class="usagi-form" aria-label="Publicação manual">
<label for="usagi-publish-file">JAR gerado anteriormente</label>
<input id="usagi-publish-file" type="file" accept=".jar">
<button id="usagi-publish-upload" class="secondary" type="button">Publicar JAR selecionado</button>
<h3>JARs locais</h3>
<ul id="usagi-local"></ul>
</fieldset>
<h3>Catálogo publicado</h3>
<ul id="usagi-published"></ul>
<p id="usagi-publication-message" aria-live="polite"></p>
</div>
</div></div>
__USAGI_PENDING__
</section>
</main>
<script>
const el = id => document.getElementById(id);

for (const name of ['mihon', 'usagi']) {
  el(name + '-tab').addEventListener('click', () => {
    for (const target of ['mihon', 'usagi']) {
      el(target + '-tab').setAttribute('aria-pressed', String(target === name));
      el(target + '-panel').hidden = target !== name;
    }
    refreshPending(name);
    if (name === 'usagi') refreshPublication();
  });
}

async function api(path, options) {
  const response = await fetch(path, options);
  const data = await response.json();
  if (!response.ok) throw new Error(data.error || 'Falha no painel');
  return data;
}

function post(path, values) {
  return api(path, {method: 'POST', body: new URLSearchParams(values)});
}

function jobControls({logs, status, controls, onStart, onDone}) {
  return async request => {
    controls.disabled = true;
    status.textContent = 'Executando';
    logs.textContent = '';
    try {
      if (onStart) onStart();
      const {job} = await request();
      let after = 0;
      for (;;) {
        const data = await api('/api/logs?job=' + job + '&after=' + after);
        if (data.logs.length) {
          logs.textContent += (after ? '\n' : '') + data.logs.join('\n');
          logs.scrollTop = logs.scrollHeight;
          after += data.logs.length;
        }
        if (!data.running) {
          const result = data.result || {artifacts: [], manual: [], errors: []};
          status.textContent = result.pending ? result.pending + ' pendente(s)' : data.returncode === 0 ? 'Concluído' : 'Verifique o resultado';
          await onDone(job, result);
          break;
        }
        await new Promise(resolve => setTimeout(resolve, 900));
      }
    } catch (error) {
      logs.textContent += (logs.textContent ? '\n' : '') + error.message;
      status.textContent = 'Erro';
    } finally {
      controls.disabled = false;
    }
  };
}

async function refreshModules() {
  const {modules} = await api('/api/extensions');
  const list = el('modules');
  const options = el('usagi-modules');
  list.replaceChildren();
  options.replaceChildren();
  for (const module of modules) {
    const li = document.createElement('li');
    const code = document.createElement('code');
    const remove = document.createElement('button');
    const option = document.createElement('option');
    code.textContent = module;
    remove.textContent = 'Remover';
    remove.className = 'remove';
    remove.dataset.remove = module;
    option.value = module;
    li.append(code, remove);
    list.append(li);
    options.append(option);
  }
  if (!modules.length) {
    const li = document.createElement('li');
    li.textContent = 'Nenhuma extensão ativa';
    list.append(li);
  }
}

function publicationLabel(state) {
  const stages = ['JAR local'];
  if (state.validated) stages.push('Validado');
  if (state.published) stages.push('Publicado no GitHub');
  if (state.catalogUpdated) stages.push('Catálogo atualizado');
  if (state.available) stages.push('Download verificado');
  return stages.join(' · ');
}

function secondaryButton(label, action) {
  const button = document.createElement('button');
  button.type = 'button';
  button.className = 'secondary';
  button.textContent = label;
  button.addEventListener('click', action);
  return button;
}

async function copyPublicationUrl(url) {
  const feedback = el('usagi-publication-message');
  try {
    await navigator.clipboard.writeText(url);
    feedback.textContent = 'Link copiado.';
  } catch (error) {
    feedback.textContent = 'Copie este endereço: ' + url;
  }
}

async function refreshPublication() {
  const feedback = el('usagi-publication-message');
  try {
    const data = await api('/api/usagi/publication');
    const automatic = el('usagi-auto');
    const local = el('usagi-local');
    const published = el('usagi-published');
    automatic.checked = data.automatic;
    automatic.disabled = false;
    el('usagi-catalog').value = data.catalog;
    el('usagi-auth').textContent = data.canPublish
      ? data.account + ' · acesso de escrita confirmado'
      : 'Acesso de escrita indisponível ' + (data.authError || '');
    local.replaceChildren();
    for (const artifact of data.local) {
      const item = document.createElement('li');
      const detail = document.createElement('div');
      const filename = document.createElement('strong');
      const status = document.createElement('div');
      filename.textContent = artifact.name + (artifact.version ? ' · ' + artifact.version : '');
      status.textContent = publicationLabel(artifact);
      detail.append(filename, status);
      if (artifact.error) {
        const error = document.createElement('div');
        error.textContent = artifact.error;
        detail.append(error);
      }
      const publish = secondaryButton(
        artifact.error ? 'Repetir publicação' : artifact.available ? 'Verificar novamente' : 'Publicar',
        () => runUsagiPublication(() => post('/api/usagi/publish', {identifier: artifact.id})),
      );
      item.append(detail, publish);
      local.append(item);
    }
    if (!data.local.length) {
      const item = document.createElement('li');
      item.textContent = 'Nenhum JAR local.';
      local.append(item);
    }
    published.replaceChildren();
    for (const artifact of data.published) {
      const item = document.createElement('li');
      const detail = document.createElement('div');
      detail.textContent = artifact.name + ' · ' + artifact.versionName;
      const url = artifact.resources?.jarUrl;
      item.append(detail);
      if (url) item.append(secondaryButton('Copiar link do JAR', () => copyPublicationUrl(url)));
      published.append(item);
    }
    if (!data.published.length) {
      const item = document.createElement('li');
      item.textContent = data.catalogError ? 'Não foi possível consultar o catálogo.' : 'Nenhuma extensão publicada.';
      published.append(item);
    }
  } catch (error) {
    feedback.textContent = error.message;
  }
}

function showUsagiResults(job, result) {
  const list = el('usagi-results');
  for (const [index, artifact] of result.artifacts.entries()) {
    const item = document.createElement('li');
    const link = document.createElement('a');
    const path = document.createElement('code');
    const ids = document.createElement('p');
    link.href = '/api/usagi/artifact?job=' + job + '&index=' + index;
    link.textContent = 'Baixar ' + artifact.name;
    path.textContent = artifact.path;
    ids.textContent = artifact.sourceIds.length
      ? 'Fontes no Usagi: ' + artifact.sourceIds.map(id => 'EXTERNAL_' + id).join(', ')
      : 'Consulte o ID na fonte instalada ou no catálogo da mesma extensão.';
    item.append(link, path, ids);
    if (artifact.publication) {
      const state = document.createElement('p');
      state.textContent = publicationLabel(artifact.publication) + ' · Instalação no Usagi pendente de teste Android';
      item.append(state);
      if (artifact.publication.url) {
        item.append(secondaryButton('Copiar link do JAR', () => copyPublicationUrl(artifact.publication.url)));
      }
    }
    list.append(item);
  }
  for (const message of [...result.manual, ...result.errors]) {
    const item = document.createElement('li');
    item.textContent = message;
    list.append(item);
  }
  el('usagi-output').hidden = false;
}

const runMihon = jobControls({
  logs: el('logs'), status: el('status'), controls: el('start'),
  onDone: async () => { await refreshModules(); await refreshPending('mihon'); },
});
const usagiJobDisplay = {
  logs: el('usagi-logs'), status: el('usagi-status'),
  onStart: () => {
    el('usagi-results').replaceChildren();
    el('usagi-output').hidden = true;
  },
  onDone: async (job, result) => {
    showUsagiResults(job, result);
    await refreshPending('usagi');
    await refreshPublication();
  },
};
const runUsagi = jobControls({...usagiJobDisplay, controls: el('usagi-actions')});
const runUsagiPublication = jobControls({...usagiJobDisplay, controls: el('usagi-publication-actions')});

const pendingPanels = new Map();

async function refreshPending(platform) {
  const panel = pendingPanels.get(platform);
  try {
    panel.data = await api('/api/pending?platform=' + platform);
    panel.selected = new Set([...panel.selected].filter(id =>
      panel.data.some(row => row.id === id && row.status === 'pending')));
    panel.render();
  } catch (error) {
    panel.message.textContent = error.message;
  }
}

for (const root of document.querySelectorAll('.pending-panel')) {
  const platform = root.dataset.platform;
  const get = name => root.querySelector('[data-' + name + ']');
  const panel = {data: [], selected: new Set(), message: get('message')};
  pendingPanels.set(platform, panel);
  const active = () => panel.data.filter(row => row.status === 'pending');
  const visible = () => active().filter(row => {
    const term = get('search').value.toLowerCase().trim();
    return (!get('filter').value || row.category === get('filter').value)
      && [row.url, row.name, row.module].some(value => value.toLowerCase().includes(term));
  });
  async function act(action, ids, edit) {
    panel.message.textContent = '';
    try {
      const params = new URLSearchParams({platform});
      if (ids) ids.forEach(id => params.append('id', id));
      if (action === 'copy') {
        const text = [...new Set(active().filter(row => ids.includes(row.id)).map(row => row.url).filter(Boolean))].join('\n');
        if (text) await navigator.clipboard.writeText(text);
      } else if (['all', 'selected', 'report'].includes(action)) {
        params.set('format', action === 'report' ? 'json' : 'txt');
        location.href = '/api/pending/export?' + params;
      } else if (action === 'clear' || action === 'remove') {
        if (action === 'clear' && !confirm('Limpar todas as pendências de ' + platform + '?')) return;
        await post('/api/pending/remove', {platform, ids: JSON.stringify(ids), confirm: action === 'clear' ? '1' : '0'});
        await refreshPending(platform);
      } else {
        const runner = platform === 'mihon' ? runMihon : runUsagi;
        runner(() => post('/api/pending/retry', {platform, ids: JSON.stringify(ids), edit: JSON.stringify(edit || {})}));
      }
    } catch (error) {
      panel.message.textContent = error.message;
    }
  }
  function editRow(row) {
    const url = prompt('URL da fonte', row.url);
    if (url === null) return;
    const name = prompt('Nome para nova extensão (opcional)', row.name);
    if (name === null) return;
    const slug = prompt('Slug para nova extensão (opcional)', row.slug);
    if (slug === null) return;
    const language = prompt('Idioma: auto, pt-BR, en, es ou ja', row.language || 'auto');
    if (language === null) return;
    const nsfw = prompt('Classificação NSFW: auto, true ou false', row.options.nsfw || 'auto');
    if (nsfw === null) return;
    act('retry', [row.id], {url, name, slug, language, nsfw});
  }
  function display(row) {
    const item = document.createElement('li');
    const detail = document.createElement('div');
    const title = document.createElement('strong');
    const url = document.createElement('small');
    const status = document.createElement('small');
    title.textContent = row.name || row.module || row.url || 'Arquivo local';
    url.textContent = row.url || row.artifact;
    status.textContent = [row.language, row.stage, row.category, row.message, row.attempts + ' tentativa(s)'].filter(Boolean).join(' · ');
    detail.append(title, url, status);
    if (platform === 'mihon' && row.options?.commit) {
      const commit = document.createElement('small');
      commit.textContent = 'Commit ' + row.options.commit.slice(0, 12) + ' · ' + (row.options.remoteStatus || 'preparado');
      detail.append(commit);
      if (/^https:\/\/github\.com\/code-by-alef\/extensoes_mihon\/actions\/runs\/\d+$/.test(row.options.runUrl || '')) {
        const run = document.createElement('a');
        run.href = row.options.runUrl;
        run.textContent = 'Abrir execução no GitHub Actions';
        run.target = '_blank';
        run.rel = 'noopener';
        detail.append(run);
      }
    }
    if (row.status === 'pending') {
      const select = document.createElement('input');
      select.type = 'checkbox';
      select.checked = panel.selected.has(row.id);
      select.setAttribute('aria-label', 'Selecionar ' + title.textContent);
      select.addEventListener('change', () => select.checked ? panel.selected.add(row.id) : panel.selected.delete(row.id));
      item.append(select);
    }
    item.append(detail);
    if (row.status === 'pending') item.append(
      secondaryButton(platform === 'mihon' && row.stage === 'catálogo' ? 'Retomar publicação remota' : 'Reprocessar', () => act('retry', [row.id])),
      secondaryButton('Editar e tentar', () => editRow(row)),
      secondaryButton('Remover', () => act('remove', [row.id])),
    );
    return item;
  }
  panel.render = () => {
    const rows = active();
    const filter = get('filter');
    const selectedCategory = filter.value;
    filter.replaceChildren(new Option('Todos os tipos', ''), ...[...new Set(rows.map(row => row.category))].sort().map(value => new Option(value, value)));
    filter.value = [...filter.options].some(option => option.value === selectedCategory) ? selectedCategory : '';
    get('total').textContent = '(' + rows.length + ')';
    get('rows').replaceChildren(...visible().map(display));
    get('resolved').replaceChildren(...panel.data.filter(row => row.status === 'resolved').map(display));
  };
  get('filter').addEventListener('change', panel.render);
  get('search').addEventListener('input', panel.render);
  root.addEventListener('click', event => {
    const action = event.target.dataset.action;
    if (!action) return;
    if (action === 'select') {
      visible().forEach(row => panel.selected.add(row.id));
      panel.render();
      return;
    }
    const ids = ['copy', 'selected', 'retry'].includes(action) ? [...panel.selected] : null;
    if (ids && !ids.length) {
      panel.message.textContent = 'Selecione ao menos uma pendência.';
      return;
    }
    act(action, ids);
  });
}
refreshPending('mihon');

el('usagi-copy-catalog').addEventListener('click', () => copyPublicationUrl(el('usagi-catalog').value));
el('usagi-auto').addEventListener('change', async event => {
  const checkbox = event.target;
  checkbox.disabled = true;
  try {
    await post('/api/usagi/settings', {automatic: checkbox.checked ? '1' : '0'});
    el('usagi-publication-message').textContent = checkbox.checked
      ? 'Publicação automática ativada.' : 'Publicação automática desativada.';
  } catch (error) {
    checkbox.checked = !checkbox.checked;
    el('usagi-publication-message').textContent = error.message;
  } finally {
    checkbox.disabled = false;
  }
});

el('usagi-publish-upload').addEventListener('click', () => {
  const file = el('usagi-publish-file').files[0];
  if (!file) return alert('Selecione um JAR já gerado');
  runUsagiPublication(() => api('/api/usagi/publish-upload', {
    method: 'POST',
    headers: {'Content-Type': 'application/octet-stream', 'X-Extension-Name': encodeURIComponent(file.name)},
    body: file,
  }));
});

el('start').addEventListener('click', () => {
  const urls = el('urls').value.trim();
  if (!urls) return alert('Informe ao menos uma URL');
  runMihon(() => post('/api/add', {
    urls, language: el('language').value, nsfw: el('nsfw').value, push: el('push').checked ? '1' : '0',
    name: el('mihon-name').value.trim(), slug: el('mihon-slug').value.trim(),
  }));
});

el('usagi-build').addEventListener('click', () => {
  const urls = el('usagi-urls').value.trim();
  if (!urls) return alert('Informe ao menos uma URL');
  runUsagi(() => post('/api/usagi', {
    urls, language: el('usagi-language').value, nsfw: el('usagi-nsfw').value,
    name: el('usagi-name').value.trim(), slug: el('usagi-slug').value.trim(),
  }));
});

el('usagi-adapt').addEventListener('click', () => {
  const module = el('usagi-module').value.trim();
  if (!module) return alert('Informe um módulo existente');
  runUsagi(() => post('/api/usagi', {module}));
});

el('usagi-import').addEventListener('click', () => {
  const file = el('usagi-file').files[0];
  if (!file) return alert('Selecione um arquivo APK ou JAR');
  runUsagi(() => api('/api/usagi/upload', {
    method: 'POST',
    headers: {'Content-Type': 'application/octet-stream', 'X-Extension-Name': encodeURIComponent(file.name)},
    body: file,
  }));
});

el('modules').addEventListener('click', async event => {
  const module = event.target.dataset.remove;
  if (!module || !confirm('Remover ' + module + ' da lista?')) return;
  try {
    await post('/api/remove', {module});
    await refreshModules();
  } catch (error) {
    alert(error.message);
  }
});
</script></body></html>'''


class Handler(BaseHTTPRequestHandler):
    def reply(self, value, status=200, content_type="application/json; charset=utf-8"):
        data = value if isinstance(value, bytes) else json_bytes(value)
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path == "/":
            self.reply(home_page().encode("utf-8"), content_type="text/html; charset=utf-8")
        elif parsed.path == "/api/extensions":
            self.reply({"modules": modules()})
        elif parsed.path in ("/api/pending", "/api/pending/export"):
            params = urllib.parse.parse_qs(parsed.query)
            platform = params.get("platform", [""])[0]
            if platform not in pending.PLATFORMS or not self.local_usagi_request():
                self.reply({"error": "Plataforma ou origem inválida"}, 400)
                return
            rows = pending.select(platform, params.get("id"))
            if parsed.path == "/api/pending/export":
                detailed = params.get("format", ["txt"])[0] == "json"
                data = pending.export(rows, detailed)
                self.send_response(200)
                self.send_header("Content-Type", "application/json" if detailed else "text/plain; charset=utf-8")
                self.send_header("Content-Disposition", f"attachment; filename=pendencias-{platform}." + ("json" if detailed else "txt"))
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            else:
                self.reply(rows)
        elif parsed.path == "/api/usagi/publication":
            if not self.local_usagi_request():
                self.reply({"error": "Use o endereço local do painel"}, 403)
                return
            try:
                self.reply(publication_status())
            except (OSError, ValueError) as error:
                self.reply({"error": str(error)}, 500)
        elif parsed.path == "/api/usagi/artifact":
            params = urllib.parse.parse_qs(parsed.query)
            job = JOBS.get(params.get("job", [""])[0])
            index = params.get("index", [""])[0]
            artifacts = job.result.get("artifacts", []) if job is not None else []
            try:
                number = int(index)
                if number < 0:
                    raise ValueError
                artifact = artifacts[number]
                file = Path(artifact["path"]).open("rb")
            except (ValueError, IndexError, OSError):
                self.reply({"error": "Artefato indisponível"}, 404)
                return
            with file:
                self.send_response(200)
                self.send_header("Content-Type", "application/java-archive")
                self.send_header("Content-Disposition", f'attachment; filename="{artifact["name"]}"')
                self.send_header("Content-Length", str(Path(artifact["path"]).stat().st_size))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                shutil.copyfileobj(file, self.wfile)
        elif parsed.path == "/api/logs":
            params = urllib.parse.parse_qs(parsed.query)
            job = JOBS.get(params.get("job", [LATEST_JOB])[0] or "")
            if job is None:
                self.reply({"logs": [], "running": False})
                return
            try:
                after = max(0, int(params.get("after", ["0"])[0]))
            except ValueError:
                self.reply({"error": "Posição de log inválida"}, 400)
                return
            running = job.running
            self.reply({"logs": job.logs[after:], "running": running, "returncode": job.returncode, "result": {} if running else job.result})
        else:
            self.reply({"error": "Not found"}, 404)

    def do_POST(self):
        if self.path.startswith(("/api/usagi", "/api/pending")) and not self.local_usagi_request():
            self.reply({"error": "Use o endereço local do painel"}, 403)
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            self.reply({"error": "Tamanho do pedido inválido"}, 400)
            return
        file_routes = ("/api/usagi/upload", "/api/usagi/publish-upload")
        limit = MAX_UPLOAD if self.path in file_routes else MAX_FORM_SIZE
        if length < 0 or length > limit:
            self.reply({"error": "O pedido excede o tamanho permitido"}, 413)
            return
        if self.path in file_routes:
            name = urllib.parse.unquote(self.headers.get("X-Extension-Name", ""))
            publish_only = self.path == "/api/usagi/publish-upload"
            extensions = (".jar",) if publish_only else (".apk", ".jar")
            if (
                self.headers.get_content_type() != "application/octet-stream"
                or not name.lower().endswith(extensions)
                or not length
            ):
                self.reply({"error": "Selecione um JAR" if publish_only else "Selecione um APK ou JAR"}, 400)
                return
            upload = (name, self.rfile.read(length))
            task = execute_usagi_publication if publish_only else execute_usagi
            self.reply_job(new_job("usagi", lambda job: task(job, upload=upload)))
            return

        try:
            data = urllib.parse.parse_qs(self.rfile.read(length).decode("utf-8"))
        except UnicodeDecodeError:
            self.reply({"error": "Use texto codificado em UTF-8"}, 400)
            return
        if self.path in ("/api/pending/retry", "/api/pending/remove"):
            self.handle_pending(data)
            return
        language = data.get("language", ["auto"])[0]
        nsfw = data.get("nsfw", ["auto"])[0]
        name = data.get("name", [""])[0].strip()
        slug = data.get("slug", [""])[0].strip()
        if language not in (*LANG_SOURCES, "auto") or nsfw not in ("auto", "true", "false"):
            self.reply({"error": "Idioma ou classificação inválidos"}, 400)
            return
        if self.path == "/api/add":
            urls = data.get("urls", [""])[0].strip()
            if not urls:
                self.reply({"error": "Informe ao menos uma URL"}, 400)
                return
            urls = ",".join(url.strip() for url in urls.replace("\n", ",").split(",") if url.strip())
            if not urls:
                self.reply({"error": "Informe ao menos uma URL"}, 400)
                return
            auto_push = data.get("push", ["0"])[0] == "1"
            if (name or slug) and "," in urls:
                self.reply({"error": "Informe uma única URL para definir nome ou slug."}, 400)
                return
            self.reply_job(new_job("mihon", lambda job: execute_job(job, urls, language, nsfw, auto_push, name=name, slug=slug)))
        elif self.path == "/api/usagi":
            urls = [url.strip() for url in data.get("urls", [""])[0].replace("\n", ",").split(",") if url.strip()]
            module = data.get("module", [""])[0].strip()
            if bool(urls) == bool(module):
                self.reply({"error": "Informe URLs ou um módulo existente"}, 400)
                return
            if (name or slug) and len(urls) != 1:
                self.reply({"error": "Informe uma única URL para definir nome ou slug."}, 400)
                return
            self.reply_job(new_job("usagi", lambda job: execute_usagi(job, urls=urls, language=language, nsfw=nsfw, module=module, name=name, slug=slug)))
        elif self.path == "/api/usagi/settings":
            value = data.get("automatic", [""])[0]
            if value not in ("0", "1"):
                self.reply({"error": "Preferência de publicação inválida"}, 400)
                return
            try:
                set_automatic(value == "1")
                self.reply({"automatic": value == "1"})
            except OSError as error:
                self.reply({"error": str(error)}, 500)
        elif self.path == "/api/usagi/publish":
            identifier = data.get("identifier", [""])[0]
            self.reply_job(new_job("usagi", lambda job: execute_usagi_publication(job, identifier=identifier)))
        elif self.path == "/api/remove":
            module = data.get("module", [""])[0]
            lines = LIST_FILE.read_text(encoding="utf-8").splitlines() if LIST_FILE.exists() else []
            if module not in lines:
                self.reply({"error": "Módulo não está na lista"}, 404)
                return
            LIST_FILE.write_text("\n".join(line for line in lines if line != module) + "\n", encoding="utf-8")
            self.reply({"modules": modules()})
        else:
            self.reply({"error": "Not found"}, 404)

    def local_usagi_request(self) -> bool:
        host = self.headers.get("Host", "")
        origin = self.headers.get("Origin")
        port = self.server.server_port
        return host in {f"{HOST}:{port}", f"localhost:{port}"} and origin in (None, f"http://{host}")

    def handle_pending(self, data: dict) -> None:
        platform = data.get("platform", [""])[0]
        try:
            ids = json.loads(data.get("ids", ["null"])[0])
            edit = json.loads(data.get("edit", ["{}"])[0])
            if platform not in pending.PLATFORMS or (ids is not None and (
                not isinstance(ids, list) or not all(isinstance(item, str) for item in ids)
            )):
                raise ValueError("Plataforma ou seleção inválida.")
            if not isinstance(edit, dict) or not all(
                key in {"url", "name", "slug", "language", "nsfw"} and isinstance(value, str) and len(value) <= 500
                for key, value in edit.items()
            ):
                raise ValueError("Configuração inválida.")
            if edit.get("url") and not pending.safe_url(edit["url"]):
                raise ValueError("Informe uma URL HTTP ou HTTPS.")
            if "url" in edit:
                edit["url"] = pending.safe_url(edit["url"])
            if edit.get("language", "auto") not in (*LANG_SOURCES, "auto") or edit.get("nsfw", "auto") not in ("auto", "true", "false"):
                raise ValueError("Idioma ou classificação inválidos.")
            if self.path == "/api/pending/remove":
                if ids is None and data.get("confirm", ["0"])[0] != "1":
                    raise ValueError("Confirme a limpeza das pendências.")
                pending.remove(platform, ids)
                self.reply({"ok": True})
                return
            rows = [row for row in pending.select(platform, ids) if row["status"] == "pending"]
            if not rows:
                raise ValueError("Nenhuma pendência selecionada.")
            self.reply_job(new_job(platform, lambda job: retry_batch(job, platform, rows, edit)))
        except (OSError, ValueError) as error:
            self.reply({"error": str(error)}, 400)

    def reply_job(self, job: Job | None) -> None:
        if job is None:
            self.reply({"error": "Já existe um build em execução"}, 409)
        else:
            self.reply({"job": job.id})

    def log_message(self, format, *args):
        return


class PanelServer(ThreadingHTTPServer):
    # On Windows, SO_REUSEADDR can let another server bind to the same port.
    allow_reuse_address = sys.platform != "win32"


def main() -> int:
    parser = argparse.ArgumentParser(description="Inicia o painel local de extensões.")
    parser.add_argument("--open-browser", action="store_true", help="Abre o painel no navegador padrão.")
    args = parser.parse_args()

    try:
        try:
            server = PanelServer((HOST, PORT), Handler)
        except OSError as error:
            if error.errno not in (errno.EACCES, errno.EADDRINUSE) and getattr(error, "winerror", None) not in (10013, 10048):
                raise
            print(f"Porta {PORT} indisponível. Selecionando outra porta local.", flush=True)
            server = PanelServer((HOST, 0), Handler)
    except OSError as error:
        print(f"Não foi possível iniciar o painel em {HOST} ({error}).", file=sys.stderr, flush=True)
        return 1

    with server:
        url = f"http://{HOST}:{server.server_port}"
        print(f"Painel disponível em {url}", flush=True)
        if args.open_browser:
            try:
                browser_opened = webbrowser.open(url)
            except (OSError, webbrowser.Error):
                browser_opened = False
            if not browser_opened:
                print(f"Abra {url} no navegador.", flush=True)

        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
