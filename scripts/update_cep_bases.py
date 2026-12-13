#!/usr/bin/env python3
"""Acrescenta os CEPs da comunidade às bases já publicadas.

Roda no GitHub Actions do repositório de dados, sem refazer o IBGE nem o OSM:

    python scripts/update_cep_bases.py release/

A pasta tem o manifest.json e os cep_*.db.gz da release. Os envios vêm do
Worker (EXPORT_URL e EXPORT_KEY no ambiente) ou de --reports arquivo.json.
A base oficial nunca é sobrescrita: vale a mesma trava dos CEPs do OSM
(build_cep_databases.enrich). Reescreve só o que ganhou CEP e lista esses
arquivos em changed.txt.
"""

import argparse
import gzip
import json
import os
import shutil
import tempfile
import urllib.request
from pathlib import Path

from build_cep_databases import enrich, publish, read_database, save_manifest, write_database
from merge_community_ceps import merge, reports


def fetch(url, key, target):
    """Todas as páginas do /export, uma por linha, no formato que o merge lê."""
    after = 0
    with open(target, "w", encoding="utf-8") as out:
        while after is not None:
            request = urllib.request.Request(
                f"{url}?after={after}",
                # A Cloudflare recusa o User-Agent padrão do urllib.
                headers={"Authorization": f"Bearer {key}", "User-Agent": "rotascan-cep-data"},
            )
            with urllib.request.urlopen(request, timeout=60) as response:
                page = json.load(response)
            out.write(json.dumps(page) + "\n")
            after = page[0]["next"]


def update(folder, ceps):
    """Devolve os arquivos regravados."""
    manifest = json.loads((folder / "manifest.json").read_text("utf-8"))
    entries, changed = {}, []
    with tempfile.TemporaryDirectory() as work:
        for uf, entry in manifest["files"].items():
            name = f"cep_{uf}.db.gz"  # nunca o nome que veio no arquivo
            database = Path(work) / name.removesuffix(".gz")
            with gzip.open(folder / name, "rb") as packed, open(database, "wb") as out:
                shutil.copyfileobj(packed, out, 1 << 20)
            rows = read_database(database)
            known = {row[0] for row in rows}
            enriched, _ = enrich(rows, ({}, {}), ceps)
            new = [row for row in enriched if row[0] not in known]
            if not new:
                continue
            entries[uf] = publish(database, write_database(sorted(rows + new), database))
            shutil.move(database.with_name(name), folder / name)
            changed.append(name)
            print(f"{uf}: {len(new)} CEP(s) novo(s)")
    if changed:
        save_manifest(folder, entries, manifest.get("source"))
    return changed


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("folder", type=Path, help="manifest.json e cep_*.db.gz")
    parser.add_argument("--reports", type=Path, help="em vez de consultar o Worker")
    args = parser.parse_args()

    source = args.reports
    if source is None:
        url, key = os.environ.get("EXPORT_URL"), os.environ.get("EXPORT_KEY")
        if not url or not key:
            raise SystemExit("Defina a variável EXPORT_URL e o segredo EXPORT_KEY.")
        source = args.folder / "envios.jsonl"
        fetch(url, key, source)
    ceps = merge(reports(source))
    changed = update(args.folder, ceps)
    (args.folder / "changed.txt").write_text("".join(f"{n}\n" for n in changed), "utf-8", newline="\n")
    print(f"{len(ceps)} CEPs enviados, {len(changed)} base(s) atualizada(s)")


if __name__ == "__main__":
    main()
