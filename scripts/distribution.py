"""Per-package publication policy stored alongside each platform's catalogs."""
import json
from pathlib import Path
import re

FILE = "distribution.json"


def read(repo):
    path = repo / FILE
    if path.is_symlink():
        raise ValueError("Política de distribuição inválida.")
    return json.loads(path.read_text("utf-8")) if path.exists() else {}


def write(repo, records):
    (repo / FILE).write_text(json.dumps(records, indent=2, sort_keys=True, ensure_ascii=False)+"\n", "utf-8")


def protected(record):
    return record.get("removed") or record.get("method") == "official"


def guard(record, code, source_ids, *, method="local", authorize=False):
    if not record:
        return
    if protected(record) and not authorize:
        raise ValueError("Proteção de distribuição ativa. Use a recriação ou importação explícita no gerenciador.")
    if code < record["code"]:
        raise ValueError("Versão inferior à anteriormente distribuída.")
    if sorted(map(str, source_ids)) != sorted(record["ids"]):
        raise ValueError("IDs diferentes dos distribuídos anteriormente.")
    if (record.get("removed") or record.get("method") != method) and code == record["code"]:
        raise ValueError("Use Restaurar para recuperar a mesma versão ou distribua uma versão superior.")


def save_release(repo, pkg, code, ids, proof=None, *, method="local"):
    records = read(repo)
    entry = dict(method=method, code=code, ids=sorted(map(str, ids)))
    if proof:
        entry.update(method="official", source=proof["source"], tag=proof["tag"], hashes=proof["hashes"],
                     original=proof["entry"]["apk"], license=proof["license"], components=proof["components"])
        folder = repo / "licenses"
        if folder.is_symlink() or not re.fullmatch(r"[\w.]+", pkg):
            raise ValueError("Destino de atribuição inválido.")
        folder.mkdir(exist_ok=True)
        license_path = folder / (pkg+".txt")
        if license_path.is_symlink():
            raise ValueError("Arquivo de licença inválido.")
        text = (Path(__file__).resolve().parents[1]/"LICENSE").read_text("utf-8")
        license_path.write_text(f"Keiyoushi contributors · {pkg}\nhttps://github.com/keiyoushi/extensions-source/tree/"
                                + proof["source"] + "\n" + proof["entry"]["apk"] + "\n"
                                + ", ".join(proof["components"]) + "\n"
                                + ("Usagi: original APK wrapped for TsukiMix." if proof.get("usagi") else
                                   "Mihon: APK re-signed by the personal repository. Original JAR unchanged.")
                                + "\n\n" + text + ("\n\n" + proof["chromiumNotice"] if proof.get("chromiumNotice") else ""), "utf-8")
    records[pkg] = entry
    write(repo, records)
