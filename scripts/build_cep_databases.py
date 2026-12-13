#!/usr/bin/env python3
"""Gera as bases de CEP do app: CNEFE (Censo 2022, IBGE) + OpenStreetMap.

    python scripts/build_cep_databases.py --uf SP
    python scripts/build_cep_databases.py --uf RJ --uf MG
    python scripts/build_cep_databases.py --all    # 27 estados + Brasil completo

O OpenStreetMap (arquivo do Brasil da Geofabrik, ~2 GB) repõe os acentos e
acrescenta os CEPs que só ele tem. Lê-lo exige `pip install osmium`; com
`--sem-osm` as bases saem só com o IBGE, usando apenas a biblioteca padrão.

Grava em build_cep_output/ um cep_<uf>.db.gz por estado, o cep_br.db.gz (quando
os 27 estão lá) e o manifest.json que o app lê. Para publicar, envie o
manifest.json e os .gz para a mesma pasta (um release do GitHub ou uma CDN) e
compile o app com --dart-define=CEP_BASE_URL=<endereço da pasta>.

Fontes (citar as duas; a base que usa o OpenStreetMap é distribuída sob ODbL):
- IBGE: CNEFE, Censo Demográfico 2022, e a API de localidades;
- (c) colaboradores do OpenStreetMap, ODbL 1.0, extrato da Geofabrik.
"""

import argparse
import array
import collections
import csv
import datetime
import gzip
import http.client
import hashlib
import io
import json
import os
import re
import shutil
import sqlite3
import sys
import time
import unicodedata
import urllib.error
import urllib.request
import zipfile
from pathlib import Path

CNEFE_URL = (
    "https://ftp.ibge.gov.br/Cadastro_Nacional_de_Enderecos_para_Fins_Estatisticos/"
    "Censo_Demografico_2022/Arquivos_CNEFE/CSV/UF/{code}_{uf}.zip"
)
CITIES_URL = "https://servicodados.ibge.gov.br/api/v1/localidades/estados/{code}/municipios"

OSM_URL = "https://download.geofabrik.de/south-america/brazil-latest.osm.pbf"

# Um CEP do OSM a mais disto do seu vizinho de número é erro de digitação.
MAX_DISTANCE = 0.3  # graus, uns 30 km

STATES = {
    "RO": 11, "AC": 12, "AM": 13, "RR": 14, "PA": 15, "AP": 16, "TO": 17,
    "MA": 21, "PI": 22, "CE": 23, "RN": 24, "PB": 25, "PE": 26, "AL": 27,
    "SE": 28, "BA": 29, "MG": 31, "ES": 32, "RJ": 33, "SP": 35, "PR": 41,
    "SC": 42, "RS": 43, "MS": 50, "MT": 51, "GO": 52, "DF": 53,
}

# Um CEP de cidade inteira cobre muitas ruas: aí a mais comum não serve, e o
# app passa a usar só a coordenada, como aproximação.
STREET_SHARE = 0.8
NEIGHBORHOOD_SHARE = 0.6

SCHEMA = (
    "CREATE TABLE cep_index (cep TEXT PRIMARY KEY, street TEXT, "
    "neighborhood TEXT, city TEXT NOT NULL, state TEXT NOT NULL, "
    "lat REAL NOT NULL, lon REAL NOT NULL) WITHOUT ROWID"
)

# ponytail: o CNEFE vem sem acentos; só as palavras mais comuns são repostas.
# Para todas, seria preciso cruzar com outra fonte (OpenStreetMap).
ACCENTED = {
    word.translate(str.maketrans("áâãàéêíóôõúç", "aaaaeeiooouc")): word
    for word in (
        "são joão josé antônio sebastião conceição praça mauá goiás paraná ceará "
        "amapá barão capitão américa áfrica itália brasília indústria comércio "
        "república independência estação união três irmão irmãos água águas "
        "vitória glória divisão chácara sítio estância balneário médico servidão "
        "piauí maranhão rondônia paraíba espírito"
    ).split()
}
SMALL_WORDS = {"de", "da", "do", "das", "dos", "e"}
ROMAN = re.compile(r"^(?=.)X{0,3}(IX|IV|V?I{0,3})$")


def pretty(name):
    """'RUA XV DE NOVEMBRO' vira 'Rua XV de Novembro'."""
    words = []
    for index, word in enumerate(name.split()):
        lower = word.lower()
        if ROMAN.match(word):
            words.append(word)
        elif index and lower in SMALL_WORDS:
            words.append(lower)
        else:
            text = ACCENTED.get(lower, lower)
            words.append(text[:1].upper() + text[1:])
    return " ".join(words)


def download(url, target, attempts=50, pause=5):
    """Baixa uma vez, retomando de onde parou se a conexão cair.

    Um download interrompido não fica no lugar do arquivo. O `If-Range` faz o
    servidor mandar tudo de novo se o arquivo mudou no meio do caminho.
    """
    if target.exists():
        print(f"já baixado: {target.name}")
        return target
    target.parent.mkdir(parents=True, exist_ok=True)
    part = target.with_name(target.name + ".part")
    part.unlink(missing_ok=True)
    print(f"baixando {url}", flush=True)
    total, version, shown = 0, None, time.monotonic()
    for attempt in range(1, attempts + 1):
        done = part.stat().st_size if part.exists() else 0
        headers = {"Range": f"bytes={done}-", "If-Range": version}
        request = urllib.request.Request(url, headers=headers if done and version else {})
        try:
            with urllib.request.urlopen(request, timeout=120) as response:
                if response.status != 206:
                    done = 0
                    total = int(response.headers.get("Content-Length") or 0)
                    version = response.headers.get("Last-Modified")
                with open(part, "ab" if done else "wb") as out:
                    while chunk := response.read(1 << 20):
                        out.write(chunk)
                        done += len(chunk)
                        if time.monotonic() - shown > 15:
                            shown = time.monotonic()
                            print(f"  {done >> 20} de {total >> 20} MB", flush=True)
            if not total or done == total:
                os.replace(part, target)
                return target
        except urllib.error.HTTPError as error:
            if error.code < 500:
                raise
            print(f"  servidor: {error}", flush=True)
        except (OSError, http.client.HTTPException) as error:
            print(f"  conexão caiu: {error}", flush=True)
        print(f"  tentativa {attempt} parou; retomando", flush=True)
        time.sleep(min(60, pause * attempt))
    raise SystemExit(f"Download incompleto de {url} após {attempts} tentativas")


def city_names(path):
    data = path.read_bytes()
    if data[:2] == b"\x1f\x8b":  # a API responde compactado
        data = gzip.decompress(data)
    return {str(city["id"]): city["nome"] for city in json.loads(data)}


def read_cnefe(archive, cities, uf):
    """Uma linha por CEP: rua e bairro dominantes e mediana das coordenadas."""
    ceps = {}
    read = skipped = 0
    with zipfile.ZipFile(archive) as source:
        with source.open(source.infolist()[0]) as raw:
            reader = csv.reader(io.TextIOWrapper(raw, encoding="utf-8-sig"), delimiter=";")
            header = next(reader)
            # Coluna ausente levanta ValueError: layout diferente do esperado.
            cep_at, city_at, locality_at, type_at, title_at, name_at, lat_at, lon_at = (
                header.index(column)
                for column in (
                    "CEP", "COD_MUNICIPIO", "DSC_LOCALIDADE", "NOM_TIPO_SEGLOGR",
                    "NOM_TITULO_SEGLOGR", "NOM_SEGLOGR", "LATITUDE", "LONGITUDE",
                )
            )
            for row in reader:
                read += 1
                if read % 2_000_000 == 0:
                    print(f"  {read // 1_000_000} milhões de endereços", flush=True)
                cep = row[cep_at]
                try:
                    lat = round(float(row[lat_at]) * 1e6)
                    lon = round(float(row[lon_at]) * 1e6)
                except ValueError:
                    skipped += 1
                    continue
                if len(cep) != 8 or not cep.isdigit() or row[city_at] not in cities:
                    skipped += 1
                    continue
                entry = ceps.get(cep)
                if entry is None:
                    entry = ceps[cep] = (array.array("i"), array.array("i"), {}, {}, {})
                lats, lons, streets, localities, codes = entry
                lats.append(lat)
                lons.append(lon)
                street = " ".join(
                    part for part in (row[type_at], row[title_at], row[name_at]) if part
                )
                streets[street] = streets.get(street, 0) + 1
                locality = sys.intern(row[locality_at])
                localities[locality] = localities.get(locality, 0) + 1
                code = sys.intern(row[city_at])
                codes[code] = codes.get(code, 0) + 1
    print(f"{read} endereços lidos, {skipped} ignorados, {len(ceps)} CEPs")

    def dominant(counts, share, total):
        name, count = max(counts.items(), key=lambda item: item[1])
        return pretty(name) if name and count >= share * total else None

    for cep in sorted(ceps):
        lats, lons, streets, localities, codes = ceps.pop(cep)
        total = len(lats)
        yield (
            cep,
            dominant(streets, STREET_SHARE, total),
            dominant(localities, NEIGHBORHOOD_SHARE, total),
            cities[max(codes.items(), key=lambda item: item[1])[0]],
            uf,
            sorted(lats)[total // 2] / 1e6,
            sorted(lons)[total // 2] / 1e6,
        )


def fold(text):
    """Sem acento e em minúsculas, para comparar."""
    decomposed = unicodedata.normalize("NFD", text.lower())
    return "".join(c for c in decomposed if not unicodedata.combining(c))


def cep_digits(value):
    digits = re.sub(r"[\s.-]", "", value or "")
    return digits if re.fullmatch(r"\d{8}", digits) else None


class OsmData:
    """O que se aproveita do OpenStreetMap: grafias e endereços com CEP."""

    def __init__(self):
        self.names = collections.defaultdict(collections.Counter)
        self.words = collections.defaultdict(collections.Counter)
        self.ceps = {}

    def add_name(self, name):
        self.names[fold(name)][name] += 1
        for word in name.split():
            self.words[fold(word)][word.lower()] += 1

    def entry(self, cep):
        entry = self.ceps.get(cep)
        if entry is None:
            entry = self.ceps[cep] = {
                "streets": {}, "suburbs": {}, "cities": {}, "lats": [], "lons": [],
            }
        return entry

    def add(self, tags, point=None):
        """Um objeto do mapa: [tags] como dicionário, [point] = (lat, lon)."""
        street = tags.get("addr:street")
        if "highway" in tags or "place" in tags:
            if name := tags.get("name"):
                self.add_name(name)
                street = street or (name if "highway" in tags else None)
        if street and "addr:street" in tags:
            self.add_name(street)
        cep = cep_digits(tags.get("addr:postcode") or tags.get("postal_code"))
        if cep is None:
            return None
        entry = self.entry(cep)
        for key, value in (
            ("streets", street),
            ("suburbs", tags.get("addr:suburb") or tags.get("addr:neighbourhood")),
            ("cities", tags.get("addr:city")),
        ):
            if value:
                entry[key][value] = entry[key].get(value, 0) + 1
        if point:
            self.add_point(cep, point)
        return cep

    def add_point(self, cep, point):
        entry = self.entry(cep)
        entry["lats"].append(point[0])
        entry["lons"].append(point[1])

    def spelling(self):
        """Grafia escolhida por nome e por palavra (sem acento -> com acento)."""

        def best(variants, share):
            accented = {v: n for v, n in variants.items() if fold(v) != v.lower()}
            if accented and sum(accented.values()) >= share * sum(variants.values()):
                return max(accented, key=accented.get)
            return None

        names = {k: v for k, c in self.names.items() if (v := best(c, 0.3))}
        words = {k: v for k, c in self.words.items() if (v := best(c, 0.5))}
        return names, words

    def save(self, path):
        names, words = self.spelling()
        data = {"names": names, "words": words, "ceps": self.ceps}
        path.write_text(json.dumps(data, ensure_ascii=False), "utf-8")


def harvest_osm(pbf):
    """Lê o extrato duas vezes: as etiquetas, depois o ponto das vias com CEP."""
    try:
        import osmium
    except ImportError:
        raise SystemExit("Para o OpenStreetMap: pip install osmium (ou use --sem-osm)")
    data = OsmData()
    wanted = collections.defaultdict(list)  # primeiro nó da via -> CEPs
    keys = osmium.filter.KeyFilter(
        "highway", "place", "addr:street", "addr:postcode", "postal_code"
    )
    entities = osmium.osm.NODE | osmium.osm.WAY
    for count, item in enumerate(
        osmium.FileProcessor(str(pbf), entities).with_filter(keys), start=1
    ):
        if count % 1_000_000 == 0:
            print(f"  OSM: {count // 1_000_000} milhões de objetos", flush=True)
        tags = dict((tag.k, tag.v) for tag in item.tags)
        if item.is_node():
            data.add(tags, (item.location.lat, item.location.lon))
        elif (cep := data.add(tags)) and len(item.nodes):
            wanted[item.nodes[0].ref].append(cep)
    if wanted:
        nodes = osmium.FileProcessor(str(pbf), osmium.osm.NODE)
        for node in nodes.with_filter(osmium.filter.IdFilter(wanted)):
            for cep in wanted[node.id]:
                data.add_point(cep, (node.location.lat, node.location.lon))
    print(f"OSM: {len(data.names)} nomes, {len(data.ceps)} CEPs")
    return data


def accent(name, spelling):
    """O nome do IBGE (sem acentos) com a grafia do OSM, inteira ou por palavra."""
    if not name:
        return name
    names, words = spelling
    if whole := names.get(fold(name)):
        return whole
    result = []
    for word in name.split():
        other = words.get(fold(word))
        if other and fold(word) == word.lower() and not ROMAN.match(word):
            word = other[:1].upper() + other[1:] if word[:1].isupper() else other
        result.append(word)
    return " ".join(result)


def enrich(rows, spelling, osm_ceps):
    """Acentua as linhas do IBGE e acrescenta os CEPs que só o OSM tem.

    Um CEP novo precisa de um vizinho do IBGE com o mesmo prefixo de 5 dígitos
    e perto dele: é o que dá a cidade e o estado, e barra CEP digitado errado.
    Devolve (linhas, quantos vieram do OSM).
    """
    result, prefixes = {}, collections.defaultdict(list)
    for cep, street, neighborhood, city, uf, lat, lon in rows:
        result[cep] = (
            cep, accent(street, spelling), accent(neighborhood, spelling),
            city, uf, lat, lon,
        )
        prefixes[cep[:5]].append(result[cep])

    def dominant(counts, share):
        if not counts:
            return None
        name, count = max(counts.items(), key=lambda item: item[1])
        return name if count >= share * sum(counts.values()) else None

    added = 0
    for cep, entry in osm_ceps.items():
        near = prefixes.get(cep[:5])
        if cep in result or not near or not entry["lats"]:
            continue
        total = len(entry["lats"])
        lat, lon = sorted(entry["lats"])[total // 2], sorted(entry["lons"])[total // 2]
        neighbor = min(near, key=lambda row: abs(int(row[0]) - int(cep)))
        if abs(neighbor[5] - lat) > MAX_DISTANCE or abs(neighbor[6] - lon) > MAX_DISTANCE:
            continue
        result[cep] = (
            cep,
            dominant(entry["streets"], STREET_SHARE),
            dominant(entry["suburbs"], NEIGHBORHOOD_SHARE),
            dominant(entry["cities"], 0.5) or neighbor[3],
            neighbor[4], lat, lon,
        )
        added += 1
    return [result[cep] for cep in sorted(result)], added


def read_database(path):
    connection = sqlite3.connect(path)
    try:
        return connection.execute("SELECT * FROM cep_index ORDER BY cep").fetchall()
    finally:
        connection.close()


def write_database(rows, target):
    temporary = target.with_suffix(".tmp")
    temporary.unlink(missing_ok=True)
    connection = sqlite3.connect(temporary)
    try:
        with connection:
            connection.execute(SCHEMA)
            connection.executemany("INSERT INTO cep_index VALUES (?,?,?,?,?,?,?)", rows)
        count = connection.execute("SELECT COUNT(*) FROM cep_index").fetchone()[0]
        connection.execute("VACUUM")
    finally:
        connection.close()
    if not count:
        temporary.unlink()
        raise SystemExit("Nenhum CEP válido: nada foi gravado.")
    os.replace(temporary, target)
    return count


def publish(database, count):
    """Compacta (sem data, para o hash se repetir) e descreve para o manifesto."""
    archive = database.with_name(database.name + ".gz")
    with open(database, "rb") as source, open(archive, "wb") as out:
        with gzip.GzipFile(filename="", fileobj=out, mode="wb", mtime=0) as packed:
            shutil.copyfileobj(source, packed, 1 << 20)
    with open(archive, "rb") as handle:
        digest = hashlib.file_digest(handle, "sha256").hexdigest()
    return {
        "name": archive.name,
        "compressed_bytes": archive.stat().st_size,
        "bytes": database.stat().st_size,
        "sha256": digest,
        "ceps": count,
    }


def save_manifest(out, entries, source):
    """Acrescenta ao manifesto que já existe: os estados podem ser gerados aos poucos."""
    path = out / "manifest.json"
    files = json.loads(path.read_text(encoding="utf-8"))["files"] if path.exists() else {}
    files.update(entries)
    manifest = {
        "version": 1,
        "generated_at": datetime.datetime.now(datetime.timezone.utc).isoformat(
            timespec="seconds"
        ),
        "source": source,
        "files": dict(sorted(files.items())),
    }
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(manifest, indent=2, ensure_ascii=False) + "\n", "utf-8")
    os.replace(temporary, path)


def build_brazil(out, source):
    target = out / "cep_br.db"
    sources = [out / f"cep_{uf.lower()}.db" for uf in STATES]
    if not all(path.exists() for path in sources):
        print("Brasil completo não gerado: faltam estados.")
        return

    def rows():
        for path in sources:
            connection = sqlite3.connect(path)
            try:
                yield from connection.execute("SELECT * FROM cep_index")
            finally:
                connection.close()

    # Um CEP na divisa pode aparecer em dois estados: vale o primeiro.
    seen = set()
    count = write_database(
        (row for row in rows() if not (row[0] in seen or seen.add(row[0]))), target
    )
    save_manifest(out, {"br": publish(target, count)}, source)
    print(f"Brasil: {count} CEPs")


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--uf", action="append", help="sigla; pode repetir")
    group.add_argument("--all", action="store_true", help="os 27 estados e o Brasil")
    parser.add_argument("--out", type=Path, default=Path("build_cep_output"))
    parser.add_argument("--cache", type=Path, help="padrão: <out>/cache")
    parser.add_argument("--sem-osm", action="store_true", help="só o IBGE")
    args = parser.parse_args()

    states = list(STATES) if args.all else [uf.upper() for uf in args.uf]
    for uf in states:
        if uf not in STATES:
            parser.error(f"estado desconhecido: {uf}")
    cache = args.cache or args.out / "cache"
    args.out.mkdir(parents=True, exist_ok=True)

    cache.mkdir(parents=True, exist_ok=True)

    # 1. Só o IBGE, um banco por estado, reaproveitado numa segunda execução.
    for uf in states:
        base = cache / f"ibge_{uf.lower()}.db"
        if base.exists():
            continue
        code = STATES[uf]
        archive = download(CNEFE_URL.format(code=code, uf=uf), cache / f"{code}_{uf}.zip")
        cities = city_names(
            download(CITIES_URL.format(code=code), cache / f"municipios_{uf}.json")
        )
        write_database(read_cnefe(archive, cities, uf), base)

    # 2. O OpenStreetMap, lido uma vez para o país todo.
    spelling, osm_ceps = ({}, {}), {}
    source = "IBGE, CNEFE, Censo Demográfico 2022"
    if not args.sem_osm:
        harvested = cache / "osm.json"
        if not harvested.exists():
            harvest_osm(download(OSM_URL, cache / "brazil-latest.osm.pbf")).save(harvested)
        data = json.loads(harvested.read_text("utf-8"))
        spelling, osm_ceps = (data["names"], data["words"]), data["ceps"]
        source += "; (c) colaboradores do OpenStreetMap (ODbL)"

    # CEPs dos motoristas (merge_community_ceps.py): entram como os do OSM.
    community = args.out / "community_ceps.json"
    if community.exists():
        osm_ceps = {**json.loads(community.read_text("utf-8")), **osm_ceps}
        source += "; contribuições da comunidade Rota Scan"

    # 3. Junta, compacta e descreve.
    for uf in states:
        rows, added = enrich(
            read_database(cache / f"ibge_{uf.lower()}.db"),
            spelling,
            osm_ceps,
        )
        database = args.out / f"cep_{uf.lower()}.db"
        count = write_database(rows, database)
        entry = publish(database, count)
        save_manifest(args.out, {uf.lower(): entry}, source)
        print(
            f"{uf}: {count} CEPs ({added} só no OSM), {entry['bytes'] / 2**20:.1f} MB, "
            f"{entry['compressed_bytes'] / 2**20:.1f} MB compactado"
        )
    if args.all:
        build_brazil(args.out, source)


if __name__ == "__main__":
    main()
