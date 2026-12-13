# Bases de CEP do Rota Scan

Bases SQLite de CEPs brasileiros com rua, bairro, cidade e coordenadas, usadas offline pelo aplicativo Rota Scan. Os arquivos estão em [Releases](../../releases): um `cep_<uf>.db.gz` por estado, `cep_br.db.gz` com o país inteiro e um `manifest.json` com tamanhos e SHA-256.

## Formato

```sql
CREATE TABLE cep_index (
  cep TEXT PRIMARY KEY, street TEXT, neighborhood TEXT,
  city TEXT NOT NULL, state TEXT NOT NULL, lat REAL NOT NULL, lon REAL NOT NULL
) WITHOUT ROWID;
```

CEPs que cobrem várias ruas ficam sem `street`, e a coordenada é o meio dos endereços.

## Fontes e licença

- **IBGE**, Cadastro Nacional de Endereços para Fins Estatísticos (CNEFE), Censo Demográfico 2022. Fonte: IBGE.
- **© colaboradores do OpenStreetMap**, extrato do Brasil da Geofabrik: grafia com acentos e CEPs mais recentes. https://www.openstreetmap.org/copyright

As bases são distribuídas sob a [Open Database License (ODbL) 1.0](https://opendatacommons.org/licenses/odbl/1-0/). Podem conter erros e lacunas.

## CEPs da comunidade

Todo domingo, o workflow `update-cep-base` acrescenta às bases desta release os
CEPs que os motoristas aprenderam na porta (CEP, rua e coordenada, sem dado
pessoal). A base oficial nunca é sobrescrita: um CEP novo só entra se houver um
vizinho com o mesmo prefixo por perto. Também dá para rodar na aba Actions.
