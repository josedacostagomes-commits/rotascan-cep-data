"""Consolida os CEPs enviados pelos motoristas para a próxima geração das bases.

A entrada é a saída do `wrangler d1 execute --json` (cloudflare-worker/README.md)
ou o JSON que o app envia (`{"version":1,"ceps":[...]}`), um por arquivo ou um
por linha (JSONL). A saída tem o mesmo formato dos CEPs do OSM, e
o build_cep_databases.py aplica a ela a mesma trava: um CEP que a base não tem só
entra se houver um vizinho com o mesmo prefixo por perto. A base oficial nunca
é sobrescrita.

    python scripts/merge_community_ceps.py envios/ --out build_cep_output/community_ceps.json
"""

import argparse
import collections
import json
import re
from pathlib import Path


def reports(path):
    """Os itens de um arquivo de envio; o que não for JSON é ignorado."""
    raw = path.read_bytes()
    # O PowerShell grava com BOM, às vezes em UTF-16.
    utf16 = raw.startswith((b"\xff\xfe", b"\xfe\xff"))
    text = raw.decode("utf-16" if utf16 else "utf-8-sig", errors="replace")
    try:
        documents = [json.loads(text)]
    except ValueError:
        documents = []
        for line in text.splitlines():
            try:
                documents.append(json.loads(line))
            except ValueError:
                pass
    for document in documents:
        if isinstance(document, list):  # exportação do D1
            for result in document:
                if isinstance(result, dict):
                    yield from result.get("results") or []
        elif isinstance(document, dict) and document.get("version") == 1:
            yield from document.get("ceps") or []


def merge(items):
    """{cep: {lats, lons, streets, suburbs, cities}}, sem os itens inválidos.

    ponytail: sem identificar quem envia (de propósito), um envio falso isolado
    só é barrado pela distância do vizinho; exigir N confirmações quando houver
    volume.
    """
    result, seen = {}, set()
    for item in items:
        if not isinstance(item, dict):
            continue
        cep, lat, lon = item.get("cep"), item.get("lat"), item.get("lng")
        if not (
            isinstance(cep, str)
            and re.fullmatch(r"\d{5}(?!000)\d{3}", cep)
            and isinstance(lat, (int, float))
            and isinstance(lon, (int, float))
            and -34 <= lat <= 6
            and -74 <= lon <= -32  # Brasil
        ):
            continue
        # Reenvio do mesmo ponto não vale como segunda confirmação.
        if (cep, lat, lon) in seen:
            continue
        seen.add((cep, lat, lon))
        entry = result.setdefault(
            cep,
            {
                "lats": [], "lons": [],
                "streets": collections.Counter(),
                "suburbs": collections.Counter(),
                "cities": collections.Counter(),
            },
        )
        entry["lats"].append(lat)
        entry["lons"].append(lon)
        for field, key in (("streets", "street"), ("suburbs", "neighborhood"), ("cities", "city")):
            value = item.get(key)
            if isinstance(value, str) and 0 < len(value.strip()) <= 80:
                entry[field][value.strip()] += 1
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("inputs", nargs="+", type=Path, help="arquivos ou pastas de envios")
    parser.add_argument("--out", type=Path, default=Path("build_cep_output/community_ceps.json"))
    args = parser.parse_args()

    files = []
    for path in args.inputs:
        files += sorted(p for p in path.rglob("*") if p.is_file()) if path.is_dir() else [path]
    result = merge(item for file in files for item in reports(file))
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(result, ensure_ascii=False), "utf-8")
    print(f"{len(result)} CEPs de {len(files)} arquivo(s) em {args.out}")


if __name__ == "__main__":
    main()
