#!/usr/bin/env python3
"""Bobina: logística de filamento 3D — PWA estática + API SQLite.

Mesmo molde do Fatia e do Rumo: Python da biblioteca padrão, sem dependências,
um index.html só, SQLite no SSD (nunca em exFAT — ver a nota do Jellyfin).
"""
from __future__ import annotations

import argparse
import difflib
import gzip
import hashlib
import hmac
import json
import mimetypes
import os
import re
import secrets
import sqlite3
import threading
import time
import urllib.parse
import urllib.request
from http import cookies
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import agente
import lexicon
import lojas
import sso  # login único: o utilizador vem do Authelia (ver sso.py)

ROOT = Path(__file__).resolve().parent
VERSAO = "1.22.0"
SESSION_COOKIE = "bobina_session"
SESSION_DIAS = int(os.environ.get("BOBINA_SESSION_DAYS", "30"))
MAX_BODY = int(os.environ.get("BOBINA_MAX_BODY", "2097152"))
PBKDF2_ROUNDS = int(os.environ.get("BOBINA_PBKDF2_ROUNDS", "260000"))
GZIP_MIN = 1024
COMPRIMIVEIS = {".html", ".css", ".js", ".json", ".svg", ".webmanifest", ".txt"}

DB: sqlite3.Connection | None = None
DB_LOCK = threading.Lock()
DATA_DIR = Path.home() / ".local/share/bobina"


def agora() -> int:
    return int(time.time())


# ------------------------------------------------------------------ esquema --

ESQUEMA = """
CREATE TABLE IF NOT EXISTS users (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  email TEXT UNIQUE NOT NULL,
  pass_hash TEXT NOT NULL,
  salt TEXT NOT NULL,
  criado_em INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS sessions (
  token TEXT PRIMARY KEY,
  user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  criado_em INTEGER NOT NULL,
  expira_em INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS settings (
  user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  chave TEXT NOT NULL,
  valor TEXT,
  PRIMARY KEY (user_id, chave)
);
-- Locais em árvore: sala > armário > prateleira > caixa. `pai_id` a NULL é raiz.
CREATE TABLE IF NOT EXISTS locais (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  nome TEXT NOT NULL,
  pai_id INTEGER REFERENCES locais(id) ON DELETE SET NULL,
  tipo TEXT DEFAULT 'prateleira',
  notas TEXT DEFAULT '',
  capacidade INTEGER DEFAULT 0,
  -- o que o contentor aceita, em JSON: {"cat": [...], "mat": [...], "cor": [...],
  -- "estado": [...]}. Vazio = aceita tudo. Quem interpreta é a aba Arrumar.
  aceita TEXT DEFAULT '',
  ordem INTEGER DEFAULT 0,
  criado_em INTEGER NOT NULL
);
-- Planos do agente. Guarda-se o plano proposto E a reversão do que foi
-- aplicado, para o "anular" não ser um exercício de memória.
CREATE TABLE IF NOT EXISTS planos (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  instrucoes TEXT DEFAULT '',
  plano TEXT NOT NULL,
  reversao TEXT DEFAULT '',
  estado TEXT DEFAULT 'proposto',
  criado_em INTEGER NOT NULL,
  aplicado_em INTEGER DEFAULT 0
);
-- Baixas de filamento pedidas pelo Fatia quando um trabalho foi mesmo impresso.
-- Guarda-se o restante ANTERIOR de cada bobine (em `detalhe`), que é o que
-- permite anular sem adivinhar. A `chave` é única de propósito: o Fatia repete
-- o pedido se carregarem duas vezes, e uma impressão só se gasta uma vez.
CREATE TABLE IF NOT EXISTS gastos (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  chave TEXT NOT NULL,
  ref TEXT DEFAULT '',
  origem TEXT DEFAULT 'fatia',
  detalhe TEXT NOT NULL,
  estado TEXT DEFAULT 'aplicado',
  criado_em INTEGER NOT NULL,
  anulado_em INTEGER DEFAULT 0
);
-- Um filamento é o PRODUTO (marca+material+cor+formato). As bobines físicas
-- que se têm em casa estão na tabela a seguir e apontam para aqui.
CREATE TABLE IF NOT EXISTS filamentos (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  marca TEXT DEFAULT '',
  material TEXT DEFAULT '',
  cor TEXT DEFAULT '',
  cor_hex TEXT DEFAULT '',
  diametro REAL DEFAULT 1.75,
  peso_g REAL DEFAULT 1000,
  densidade REAL DEFAULT 1.24,
  temp_bico INTEGER DEFAULT 0,
  temp_mesa INTEGER DEFAULT 0,
  ref TEXT DEFAULT '',
  url TEXT DEFAULT '',
  imagem TEXT DEFAULT '',
  loja TEXT DEFAULT '',
  etiquetas TEXT DEFAULT '',
  notas TEXT DEFAULT '',
  -- 0 = automático (foto da loja se houver, senão a bobine desenhada);
  -- 1 = desenhar sempre a bobine, mesmo tendo foto
  icone INTEGER DEFAULT 0,
  seguir INTEGER DEFAULT 1,
  seguir_query TEXT DEFAULT '',
  criado_em INTEGER NOT NULL,
  actualizado_em INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS bobines (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  filamento_id INTEGER NOT NULL REFERENCES filamentos(id) ON DELETE CASCADE,
  etiqueta TEXT DEFAULT '',
  local_id INTEGER REFERENCES locais(id) ON DELETE SET NULL,
  peso_liquido_g REAL DEFAULT 1000,
  restante_g REAL DEFAULT 1000,
  tara_g REAL DEFAULT 0,
  estado TEXT DEFAULT 'selado',
  preco REAL DEFAULT 0,
  moeda TEXT DEFAULT 'EUR',
  comprado_em TEXT DEFAULT '',
  comprado_loja TEXT DEFAULT '',
  comprado_url TEXT DEFAULT '',
  aberto_em TEXT DEFAULT '',
  -- 1 = ainda tem a caixa original (é onde costuma andar o exsicante)
  caixa INTEGER DEFAULT 0,
  -- 1 = está montada na impressora agora. Não é um estado: uma bobine montada
  -- continua 'aberta', e podem estar várias ao mesmo tempo (multi-material).
  na_impressora INTEGER DEFAULT 0,
  notas TEXT DEFAULT '',
  criado_em INTEGER NOT NULL,
  actualizado_em INTEGER NOT NULL
);
-- Histórico de preços: uma linha por observação, nunca se apaga por cima.
CREATE TABLE IF NOT EXISTS precos (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  filamento_id INTEGER NOT NULL REFERENCES filamentos(id) ON DELETE CASCADE,
  loja TEXT NOT NULL,
  titulo TEXT DEFAULT '',
  url TEXT DEFAULT '',
  preco REAL,
  moeda TEXT DEFAULT 'EUR',
  peso_g REAL,
  preco_kg REAL,
  stock INTEGER,
  visto_em INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_bobines_user ON bobines(user_id);
CREATE INDEX IF NOT EXISTS ix_bobines_fil ON bobines(filamento_id);
CREATE INDEX IF NOT EXISTS ix_filamentos_user ON filamentos(user_id);
CREATE INDEX IF NOT EXISTS ix_locais_user ON locais(user_id);
CREATE INDEX IF NOT EXISTS ix_precos_fil ON precos(filamento_id, visto_em);
CREATE INDEX IF NOT EXISTS ix_sessions_user ON sessions(user_id);
CREATE UNIQUE INDEX IF NOT EXISTS ix_gastos_chave ON gastos(user_id, chave);
"""


def db() -> sqlite3.Connection:
    assert DB is not None
    return DB


def abre_db(data_dir: Path) -> sqlite3.Connection:
    global DB, DATA_DIR
    DATA_DIR = data_dir
    data_dir.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(data_dir / "bobina.db", check_same_thread=False)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA foreign_keys=ON")
    con.executescript(ESQUEMA)
    # bases criadas antes da capacidade existir continuam a abrir
    colunas = {r[1] for r in con.execute("PRAGMA table_info(locais)")}
    if "capacidade" not in colunas:
        con.execute("ALTER TABLE locais ADD COLUMN capacidade INTEGER DEFAULT 0")
    if "aceita" not in colunas:
        con.execute("ALTER TABLE locais ADD COLUMN aceita TEXT DEFAULT ''")
    cols_fil = {r[1] for r in con.execute("PRAGMA table_info(filamentos)")}
    if "icone" not in cols_fil:
        con.execute("ALTER TABLE filamentos ADD COLUMN icone INTEGER DEFAULT 0")
    cols_bob = {r[1] for r in con.execute("PRAGMA table_info(bobines)")}
    if "caixa" not in cols_bob:
        con.execute("ALTER TABLE bobines ADD COLUMN caixa INTEGER DEFAULT 0")
    if "na_impressora" not in cols_bob:
        con.execute("ALTER TABLE bobines ADD COLUMN na_impressora INTEGER DEFAULT 0")
    con.commit()
    DB = con
    return con


def linhas(sql: str, args: tuple = ()) -> list[dict]:
    with DB_LOCK:
        return [dict(r) for r in db().execute(sql, args).fetchall()]


def linha(sql: str, args: tuple = ()) -> dict | None:
    r = linhas(sql, args)
    return r[0] if r else None


def executa(sql: str, args: tuple = ()) -> int:
    with DB_LOCK:
        cur = db().execute(sql, args)
        db().commit()
        return cur.lastrowid


def altera(sql: str, args: tuple = ()) -> int:
    """Como `executa`, mas devolve quantas linhas mudaram. Num UPDATE o
    `lastrowid` não quer dizer nada -- chegou a devolver 2 quando só uma bobine
    tinha sido arrastada."""
    with DB_LOCK:
        cur = db().execute(sql, args)
        db().commit()
        return cur.rowcount


# ---------------------------------------------------------------- utilizadores --

def hash_pass(password: str, salt: str) -> str:
    return hashlib.pbkdf2_hmac(
        "sha256", password.encode(), bytes.fromhex(salt), PBKDF2_ROUNDS).hex()


def cria_user(email: str, password: str) -> int:
    salt = secrets.token_hex(16)
    uid = executa(
        "INSERT INTO users(email,pass_hash,salt,criado_em) VALUES(?,?,?,?)",
        (email.strip().lower(), hash_pass(password, salt), salt, agora()))
    semear(uid)
    return uid


def verifica_user(email: str, password: str) -> dict | None:
    u = linha("SELECT * FROM users WHERE email=?", (email.strip().lower(),))
    if not u:
        return None
    if hmac.compare_digest(hash_pass(password, u["salt"]), u["pass_hash"]):
        return u
    return None


def nova_sessao(uid: int) -> str:
    token = secrets.token_urlsafe(32)
    executa("INSERT INTO sessions(token,user_id,criado_em,expira_em) VALUES(?,?,?,?)",
            (token, uid, agora(), agora() + SESSION_DIAS * 86400))
    return token


def user_da_sessao(token: str | None) -> dict | None:
    if not token:
        return None
    s = linha("SELECT user_id FROM sessions WHERE token=? AND expira_em>?",
              (token, agora()))
    if not s:
        return None
    return linha("SELECT id,email,criado_em FROM users WHERE id=?", (s["user_id"],))


def canon(texto: str, grupo: str) -> str:
    """A chave canónica de um termo, para poder comparar significados em vez de
    letras: "Black", "Preto" e "Deep Black" dão todos "preto".

    Varre frases de até três palavras (a mais longa ganha) porque "Professional
    Lab" e "Devil Design" não casam palavra a palavra. Sem termo conhecido,
    devolve o texto normalizado -- assim uma marca que o léxico não conheça
    continua a comparar-se consigo própria."""
    toks = [t for t in lexicon.norm(texto or "").split() if t]
    for i in range(len(toks)):
        for n in (3, 2, 1):
            if i + n > len(toks):
                continue
            for h in lojas._INDEX.get(" ".join(toks[i:i + n]), []):
                if h["g"] == grupo:
                    return h["c"]
    return " ".join(toks)


COR_IDENTIDADE: dict[str, list[str]] = {
    "preto": ["preto", "black", "negro", "noir", "schwarz", "nero"],
    "branco": ["branco", "white", "blanco", "blanc", "weiss", "bianco"],
    "cinzento": ["cinzento", "cinza", "grey", "gray", "gris", "grau"],
    "vermelho": ["vermelho", "red", "rojo", "rouge", "rot", "rosso"],
    "azul": ["azul", "blue", "bleu", "blau", "blu"],
    "verde": ["verde", "green", "gruen", "grun"],
    "amarelo": ["amarelo", "yellow", "amarillo", "gelb", "giallo"],
    "laranja": ["laranja", "orange", "naranja", "arancione"],
    "roxo": ["roxo", "purple", "violet", "violeta", "lila"],
    "rosa": ["rosa", "pink", "rose"],
    "castanho": ["castanho", "brown", "marron", "marrom", "braun"],
    "transparente": ["transparente", "transparent", "translucido", "translucent"],
    "madeira": ["wood", "madeira"],
    "maple": ["maple"],
    "oak": ["oak", "carvalho"],
    "walnut": ["walnut", "nogueira"],
    "cork": ["cork", "cortica"],
    "marble": ["marble", "marmore"],
}
COR_IDENT_ALIAS = {lexicon.norm(a): c for c, als in COR_IDENTIDADE.items() for a in als}
COR_IDENT_ALIASES = list(COR_IDENT_ALIAS)


def _cor_ident_token(tok: str) -> str:
    if tok in COR_IDENT_ALIAS:
        return COR_IDENT_ALIAS[tok]
    if len(tok) >= 4:
        m = difflib.get_close_matches(tok, COR_IDENT_ALIASES, n=1, cutoff=0.8)
        if m:
            return COR_IDENT_ALIAS[m[0]]
    return tok


def chave_cor(texto: str, material: str = "") -> str:
    """A cor para identidade é deliberadamente mais estreita que a cor de grupo.

    A pesquisa continua a saber que `wood`, `oak` e `walnut` são castanhos, mas
    isso não pode servir para juntar bobines diferentes. Aqui só normalizamos
    caixa, espaços, línguas e pequenos typos; palavras de material repetidas na
    cor saem quando há mais detalhe (`PLA Wood` + `Wood White` = `branco`)."""
    toks = [t for t in re.sub(r"[-/_+]+", " ", lexicon.norm(texto or "")).split() if t]
    if not toks:
        return ""
    mat = set(re.sub(r"[-/_+]+", " ", lexicon.norm(material or "")).split())
    if len(toks) > 1 and mat:
        sem_mat = [t for t in toks if t not in mat]
        if sem_mat:
            toks = sem_mat
    partes = [_cor_ident_token(t) for t in toks]
    return " ".join(sorted(set(partes)))


def chave_material(texto: str) -> str:
    """O material para efeitos de IDENTIDADE, que não é o mesmo que para pesquisa.

    O canónico do léxico reduz "PLA+" a "pla" -- e faz bem, porque quem procura
    "pla" quer ver os PLA+ também. Mas para decidir se duas bobines são a mesma
    coisa isso está errado: PLA e PLA+ são produtos diferentes, com preços
    diferentes. Aqui compara-se o texto como está escrito, só sem espaços nem
    hífenes, para "PET-G", "PET G" e "PETG" continuarem a ser o mesmo."""
    t = lexicon.norm(texto or "")
    t = re.sub(r"\bplus\b", "+", t)          # "PLA plus" é o mesmo que "PLA+"
    return re.sub(r"[\s-]+", "", t)


def filamento_igual(uid: int, f: dict) -> dict | None:
    """O filamento que já existe e é, para todos os efeitos, este.

    Comparar texto não chegava: a mesma bobine comprada na Evolt ("Black") e na
    Core XY ("Preto") ficava em dois grupos separados, com dois históricos de
    preço e duas contagens. Marca e material continuam canónicos; a cor é mais
    rígida para não juntar `Wood White` com `Wood Maple`.

    O peso não entra na conta. Um PETG Glacier White de 250 g e um de 1 kg são o
    mesmo filamento comprado em tamanhos diferentes -- e como cada bobine guarda
    o seu próprio peso e o seu próprio preço, o €/kg de cada uma continua certo
    mesmo estando as duas no mesmo grupo. Separá-las só dava dois grupos de um."""
    def chave(x: dict) -> tuple:
        return (canon(x.get("marca"), "marca"),
                chave_material(x.get("material")),
                chave_cor(x.get("cor"), x.get("material")))

    alvo = chave(f)
    for existente in linhas("SELECT * FROM filamentos WHERE user_id=?", (uid,)):
        if chave(dict(existente)) == alvo:
            return existente
    return None


def _apara(restante: float, peso: float) -> float:
    """O que resta nunca é negativo nem passa do que a bobine leva.

    Sem isto dava para pôr 900 g numa bobine de 250 g e a barra de nível ficava
    a dizer qualquer coisa. Peso desconhecido (0) deixa passar o valor."""
    try:
        r = float(restante or 0)
        p = float(peso or 0)
    except (TypeError, ValueError):
        return 0.0
    if p <= 0:
        return max(0.0, r)
    return max(0.0, min(r, p))


def _estado_pelo_peso(estado: str, restante: float, peso: float) -> str:
    """O estado segue o que resta, não o contrário.

    Uma bobine a zero está vazia e uma bobine "selada" com metade do filamento
    não existe -- se foi pesada abaixo do cheio, foi aberta. `arquivado` fica
    intocado: é uma decisão de arrumação, não um estado físico."""
    e = (estado or "").strip() or "selado"
    if e == "arquivado":
        return e
    r, p = float(restante or 0), float(peso or 0)
    if r <= 0:
        return "vazio"
    if e == "vazio":
        return "aberto"
    if p > 0 and r < p and e == "selado":
        return "aberto"
    return e


def valida_pai(uid: int, lid: int, pai_id: int | None) -> str:
    """Impede que um local fique dentro de si próprio ou de um descendente seu.

    Sem esta trava, pôr a "Oficina" dentro da "Estante A" -- que já está na
    Oficina -- fechava um anel: `caminhoLocal()` passava a subir para sempre à
    procura de uma raiz que já não existia. Devolve "" quando está tudo bem."""
    if pai_id is None:
        return ""
    if pai_id == lid:
        return "um local não pode estar dentro de si próprio"
    if not linha("SELECT 1 FROM locais WHERE id=? AND user_id=?", (pai_id, uid)):
        return "esse local não existe"
    visto: set[int] = set()
    actual: int | None = pai_id
    while actual is not None and actual not in visto:
        visto.add(actual)
        if actual == lid:
            return "isso punha o local dentro de um que já está dentro dele"
        r = linha("SELECT pai_id FROM locais WHERE id=? AND user_id=?", (actual,uid))
        actual = r["pai_id"] if r else None
    return ""


def semear(uid: int) -> None:
    """Locais de arranque — dá para mudar tudo na app, mas começar com uma
    lista vazia obriga a criar um local antes de poder guardar a primeira bobine."""
    t = agora()
    for i, (nome, tipo) in enumerate([
            ("Oficina", "sala"), ("Estante A", "estante"), ("Caixa seca", "caixa"),
            ("Junto à impressora", "impressora")]):
        executa("INSERT INTO locais(user_id,nome,pai_id,tipo,ordem,criado_em)"
                " VALUES(?,?,?,?,?,?)", (uid, nome, None, tipo, i, t))


# ------------------------------------------------------ cache das imagens --

# As fotos ficam guardadas em disco e servidas por nós. Só o endereço da loja não
# chegava: no dia em que a Evolt mexer nos ficheiros, os cartões ficam com o
# quadrado partido. Assim a foto é nossa a partir do momento em que se adiciona.
IMG_MAX = 4 * 1024 * 1024
IMG_TIPOS = {"image/jpeg": ".jpg", "image/png": ".png", "image/webp": ".webp",
             "image/gif": ".gif", "image/avif": ".avif"}
# Só se vai buscar imagens às lojas que a app conhece -- sem isto, /api/imagem
# era um proxy aberto para qualquer endereço que alguém quisesse pôr no campo.
IMG_HOSTS = (
    "evolt.pt", "corexy.pt", "reprap.pt", "qidi3d.com", "elegoo.com",
    "cdn.shopify.com", "shopify.com",
    "media-amazon.com", "ssl-images-amazon.com", "images-amazon.com",
)


def img_dir() -> Path:
    d = DATA_DIR / "imagens"
    d.mkdir(parents=True, exist_ok=True)
    return d


def img_permitida(url: str) -> bool:
    try:
        u = urllib.parse.urlparse(url)
    except Exception:  # noqa: BLE001
        return False
    if u.scheme not in ("http", "https") or not u.hostname:
        return False
    h = u.hostname.lower()
    return any(h == d or h.endswith("." + d) for d in IMG_HOSTS)


def img_local(url: str) -> Path | None:
    """Devolve o ficheiro em cache, indo buscá-lo à loja da primeira vez."""
    if not img_permitida(url):
        return None
    nome = hashlib.sha256(url.encode()).hexdigest()[:32]
    for f in img_dir().glob(nome + ".*"):
        return f
    try:
        req = urllib.request.Request(url, headers={"User-Agent": lojas.UA})
        with urllib.request.urlopen(req, timeout=20) as r:
            tipo = (r.headers.get("Content-Type") or "").split(";")[0].strip().lower()
            if tipo not in IMG_TIPOS:
                return None
            dados = r.read(IMG_MAX + 1)
    except Exception:  # noqa: BLE001
        return None
    if not dados or len(dados) > IMG_MAX:
        return None
    destino = img_dir() / (nome + IMG_TIPOS[tipo])
    destino.write_bytes(dados)
    return destino


# ------------------------------------------------- ponte para o Fatia (token) --

def ficheiro_token() -> Path:
    return DATA_DIR / "bridge.token"


def token_ponte() -> str:
    """Segredo partilhado com o Fatia, em ficheiro só legível pelo dono.

    O Fatia corre no mesmo utilizador e na mesma máquina, por isso lê o ficheiro
    e faz o pedido do lado do servidor. Assim não há CORS nem cookies entre
    portas, e não há nada para copiar de uma app para a outra."""
    f = ficheiro_token()
    if f.exists():
        t = f.read_text().strip()
        if t:
            return t
    t = secrets.token_urlsafe(24)
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(t)
    os.chmod(f, 0o600)
    return t


def dono() -> dict | None:
    """A ponte serve o primeiro utilizador registado: esta máquina é de uma
    pessoa só, tal como o Fatia e o Rumo."""
    return linha("SELECT id,email FROM users ORDER BY id LIMIT 1")


def _caminho_local(lid, locais: dict) -> str:
    """Oficina > Estante A: o Fatia mostra onde está a bobine sem ter de
    conhecer a árvore de locais. A trava do `visto` é contra um anel que tenha
    escapado ao `valida_pai()` -- aqui um ciclo era um while sem fim."""
    nomes, visto = [], set()
    while lid and lid in locais and lid not in visto:
        visto.add(lid)
        nomes.append(locais[lid]["nome"])
        lid = locais[lid]["pai_id"]
    return " › ".join(reversed(nomes))


def precos_vistos_em(uid: int) -> str:
    """A data da última vez que os preços foram vistos nas lojas.

    O Fatia tinha um campo "Preços revistos em" à mão, que ninguém se lembra de
    mexer e que envelhece a mentir. Quem anda mesmo a rever preços é o tracker
    daqui, por isso a data sai de cá."""
    r = linha("SELECT MAX(p.visto_em) v FROM precos p"
              " JOIN filamentos f ON f.id = p.filamento_id WHERE f.user_id=?", (uid,))
    v = int((r or {}).get("v") or 0)
    return time.strftime("%Y-%m-%d", time.localtime(v)) if v else ""


def bobines_para_fatia(bs: list[dict], locais: dict, peso_fil: float) -> list[dict]:
    """As bobines uma a uma, para o Fatia poder dizer de QUAL saiu o material.

    O total agregado chega para orçamentar, mas não para dar baixa: quem imprime
    sabe que gastou daquela bobine começada que está na oficina e não da selada
    que está na garagem. Vão ordenadas pelo restante -- é a ordem por que se
    costumam acabar.

    O `na_impressora` vai junto porque é a melhor pista que há: a bobine que
    está montada é, quase de certeza, a que imprimiu o trabalho. É a primeira
    coisa que a escolha automática do Fatia olha."""
    saida = []
    for b in sorted(bs, key=lambda x: float(x["restante_g"] or 0)):
        peso = float(b["peso_liquido_g"] or peso_fil or 0)
        saida.append({
            "id": b["id"],
            "etiqueta": b["etiqueta"] or "",
            "restante_g": round(float(b["restante_g"] or 0), 1),
            "peso_g": round(peso, 1),
            "estado": b["estado"] or "",
            "caixa": int(b["caixa"] or 0),
            "na_impressora": int(b["na_impressora"] or 0),
            "local": _caminho_local(b["local_id"], locais),
            "comprado_em": b["comprado_em"] or "",
            "comprado_loja": b["comprado_loja"] or "",
            "aberto_em": b["aberto_em"] or "",
            "criado_em": int(b["criado_em"] or 0),
        })
    return saida


def filamentos_para_fatia(uid: int) -> list[dict]:
    """Tudo o que o Fatia precisa para escolher um filamento sem sair de lá.

    O Fatia é uma calculadora de preços, não um inventário: daqui vai-lhe o
    número que ele não tem como saber -- o custo REAL por quilo, do que foi
    mesmo pago pelas bobines que ainda cá estão (média ponderada pelo peso) --
    e mais o que serve para o escolher com os olhos e para avisar quando o
    trabalho não cabe no que há em casa. Sem compras registadas, o custo cai
    para o melhor preço visto nas lojas; sem isso fica a zero e o Fatia pede o
    número.

    Duas decisões que não são óbvias:
    - a **cor vai resolvida em hex** (`lexicon.cor_hex`), porque do lado do
      Fatia não há léxico nenhum e a bobine desenhada lá tem de sair da mesma
      cor que sai aqui;
    - vai `origem_preco`, porque um €/kg do histórico das lojas e um €/kg do
      que se pagou não valem o mesmo num orçamento, e quem lê tem de o saber.
    """
    locais = {r["id"]: r for r in
              linhas("SELECT id,nome,pai_id FROM locais WHERE user_id=?", (uid,))}
    saida = []
    for f in linhas("SELECT * FROM filamentos WHERE user_id=? ORDER BY marca,material,cor",
                    (uid,)):
        bs = linhas("SELECT * FROM bobines WHERE filamento_id=? AND user_id=?"
                    " AND estado!='arquivado'", (f["id"], uid))
        vivas = [b for b in bs if b["estado"] != "vazio"]
        pago = sum((b["preco"] or 0) for b in bs if (b["preco"] or 0) > 0)
        kg = sum((b["peso_liquido_g"] or 0) for b in bs if (b["preco"] or 0) > 0) / 1000.0
        custo_kg = round(pago / kg, 2) if kg > 0 else 0.0
        origem = "compras" if custo_kg else ""
        # melhor preço visto nas lojas nos últimos 90 dias: serve de recurso
        # quando não há compras, e de referência mesmo quando há
        loja = linha("SELECT preco_kg,loja,url,visto_em FROM precos WHERE filamento_id=?"
                     " AND preco_kg>0 AND visto_em>? ORDER BY preco_kg LIMIT 1",
                     (f["id"], agora() - 90 * 86400))
        if not custo_kg and loja:
            custo_kg = round(loja["preco_kg"], 2)
            origem = "lojas"
        compra = linha("SELECT comprado_em,comprado_loja FROM bobines WHERE filamento_id=?"
                       " AND user_id=? AND comprado_em!='' ORDER BY comprado_em DESC LIMIT 1",
                       (f["id"], uid))
        nome = " ".join(x for x in [f["marca"], f["material"], f["cor"]] if x).strip()
        peso = float(f["peso_g"] or 1000)
        sitios = []
        for b in vivas:
            c = _caminho_local(b["local_id"], locais)
            if c and c not in sitios:
                sitios.append(c)
        saida.append({
            "id": f["id"],
            "n": nome or f"filamento #{f['id']}",
            "marca": f["marca"],
            "material": f["material"],
            "cor": f["cor"],
            "cor_hex": f["cor_hex"] or (lexicon.cor_hex(f["cor"]) or ""),
            "cor_escolhida": bool(f["cor_hex"]),
            # o Fatia desenha a bobine translúcida quando o filamento é
            # transparente, tal como a app faz
            "transparente": bool(lexicon.e_transparente(f["cor"])),
            # o Fatia orça FDM e resina: diz-lhe qual é qual (frasco vs bobine)
            "tipo": "resina" if lexicon.e_resina(f["material"]) else "filamento",
            "kg": custo_kg,
            "portes": 0,
            "origem_preco": origem,
            "preco_loja_kg": round(loja["preco_kg"], 2) if loja else 0.0,
            "loja": (loja["loja"] if loja else "") or "",
            "url": (loja["url"] if loja else "") or f["url"] or "",
            "diametro": float(f["diametro"] or 1.75),
            "peso_g": peso,
            "densidade": float(f["densidade"] or 0),
            "temp_bico": int(f["temp_bico"] or 0),
            "temp_mesa": int(f["temp_mesa"] or 0),
            "restante_g": round(sum((b["restante_g"] or 0) for b in vivas), 1),
            "capacidade_g": round(sum((b["peso_liquido_g"] or peso) for b in vivas), 1),
            "bobines": len(vivas),
            # uma a uma, para o Fatia saber de qual dar baixa
            "lista_bobines": bobines_para_fatia(vivas, locais, peso),
            "na_impressora": len([b for b in vivas if int(b["na_impressora"] or 0)]),
            "selados": len([b for b in vivas if b["estado"] == "selado"]),
            "abertos": len([b for b in vivas if b["estado"] == "aberto"]),
            "vazios": len([b for b in bs if b["estado"] == "vazio"]),
            "caixa": len([b for b in vivas if int(b["caixa"] or 0)]),
            "locais": sitios,
            "comprado_em": (compra["comprado_em"] if compra else "") or "",
            "comprado_loja": (compra["comprado_loja"] if compra else "") or "",
            "etiquetas": f["etiquetas"] or "",
        })
    return saida


def resumo_para_fatia(fils: list[dict]) -> dict:
    """O cabeçalho do seletor do Fatia: quantos filamentos, quantas bobines e
    quanto material há em casa. Vai feito daqui para os dois lados dizerem o
    mesmo número."""
    return {
        "filamentos": len(fils),
        "com_stock": len([f for f in fils if f["bobines"]]),
        "bobines": sum(f["bobines"] for f in fils),
        "total_g": round(sum(f["restante_g"] for f in fils), 1),
    }


# ------------------------------------------------------------ preferências --

# O que a app assume quando se adiciona uma bobine, para não se andar a repetir
# os mesmos cliques. Ficam no servidor e não no browser porque decidem o que é
# GRAVADO, não como se vê -- e devem valer em qualquer aparelho.
PREFS_OMISSAO = {
    "caixa": True,            # bobines novas vêm na caixa
    "desenhar": False,        # preferir a bobine desenhada à foto da loja
    "seguir": True,           # seguir os preços dos filamentos novos
    "estado": "selado",       # estado inicial de uma bobine nova
    "diametro": 1.75,
    "local": 0,               # local por omissão (0 = nenhum)
}


def prefs_de(uid: int) -> dict:
    r = linha("SELECT valor FROM settings WHERE user_id=? AND chave='preferencias'", (uid,))
    guardadas = {}
    if r and r["valor"]:
        try:
            guardadas = json.loads(r["valor"]) or {}
        except Exception:  # noqa: BLE001
            guardadas = {}
    # só se aceitam chaves conhecidas: um cliente antigo não deve poder inventar
    return {k: guardadas.get(k, v) for k, v in PREFS_OMISSAO.items()}


# ------------------------------------------------------ seguimento de preços --

INTERVALO_PADRAO_H = 24
_tracker_stop = threading.Event()


def query_de(f: dict) -> str:
    if (f.get("seguir_query") or "").strip():
        return f["seguir_query"].strip()
    return " ".join(x for x in [f.get("marca"), f.get("material"), f.get("cor")] if x)


def _tem(campo: str, termo: str) -> bool:
    """O campo contém o termo, contando sinónimos ('black' acha 'preto')."""
    termo = (termo or "").strip()
    if not termo:
        return True
    return any(re.search(r"(?<![a-z0-9])" + re.escape(a), campo)
               for a in lojas._expande(lexicon.norm(termo)))


def casa_produto(p: dict, f: dict) -> bool:
    """O produto da loja é mesmo ESTE filamento?

    Marca e material são obrigatórios quando se sabem: sem esta trava, o
    histórico de um "AzureFilm ASA preto" enchia-se de PLA da Winkle porque a
    pontuação de texto só olha para quantas palavras casam, não para quais.
    A cor fica de fora de propósito — as lojas chamam-lhe "Deep Black",
    "Traffic Black" ou "azabache" e o preço não muda por causa disso."""
    campo = lexicon.norm(f"{p['titulo']} {p.get('marca', '')}")
    return _tem(campo, f.get("marca") or "") and _tem(campo, f.get("material") or "")


def actualiza_precos(filamento_id: int, uid: int | None = None) -> dict:
    """Vai às lojas e grava as observações deste filamento."""
    f = linha("SELECT * FROM filamentos WHERE id=?", (filamento_id,))
    if not f or (uid is not None and f["user_id"] != uid):
        return {"erro": "filamento desconhecido"}
    q = query_de(f)
    if not q.strip():
        return {"erro": "sem termos para pesquisar"}
    r = lojas.busca(q, limite=8)
    t = agora()
    gravados = 0
    # uma linha por loja: a melhor correspondência que essa loja tem hoje
    melhor_por_loja: dict[str, dict] = {}
    for p in r["resultados"]:
        if p["relevancia"] < 0.6 or p["preco"] is None:
            continue
        if not casa_produto(p, f):
            continue
        atual = melhor_por_loja.get(p["loja"])
        chave = (-p["relevancia"], p["preco_kg"] or p["preco"] or 9e9)
        if atual is None or chave < (-atual["relevancia"],
                                     atual["preco_kg"] or atual["preco"] or 9e9):
            melhor_por_loja[p["loja"]] = p
    for p in melhor_por_loja.values():
        executa("INSERT INTO precos(filamento_id,loja,titulo,url,preco,moeda,peso_g,"
                "preco_kg,stock,visto_em) VALUES(?,?,?,?,?,?,?,?,?,?)",
                (filamento_id, p["loja"], p["titulo"], p["url"], p["preco"], p["moeda"],
                 p["peso_g"], p["preco_kg"], 1 if p["stock"] else 0, t))
        gravados += 1
    executa("UPDATE filamentos SET actualizado_em=? WHERE id=?", (t, filamento_id))
    return {"ok": True, "query": q, "gravados": gravados, "erros": r["erros"],
            "vistos": len(r["resultados"])}


def ciclo_tracker() -> None:
    """Corre em fundo: refresca os filamentos seguidos que já estão velhos.

    Poucos de cada vez e com pausa entre eles — cinco lojas vezes cinquenta
    filamentos de uma assentada era uma boa maneira de apanhar um bloqueio."""
    while not _tracker_stop.is_set():
        try:
            if DB is not None:
                limite = agora() - INTERVALO_PADRAO_H * 3600
                pendentes = linhas(
                    "SELECT f.id FROM filamentos f WHERE f.seguir=1 AND COALESCE("
                    " (SELECT MAX(visto_em) FROM precos p WHERE p.filamento_id=f.id), 0"
                    ") < ? ORDER BY 1 LIMIT 6", (limite,))
                for p in pendentes:
                    if _tracker_stop.is_set():
                        break
                    try:
                        actualiza_precos(p["id"])
                    except Exception:  # noqa: BLE001
                        pass
                    _tracker_stop.wait(20)
        except Exception:  # noqa: BLE001
            pass
        _tracker_stop.wait(1800)


# ------------------------------------------------------------------- HTTP --

CAMPOS_FILAMENTO = ["marca", "material", "cor", "cor_hex", "diametro", "peso_g",
                    "densidade", "temp_bico", "temp_mesa", "ref", "url", "imagem",
                    "loja", "etiquetas", "notas", "icone", "seguir", "seguir_query"]
def _local_ou_nada(v) -> int | None:
    """0 e "" vêm do select quando se escolhe "sem local". Guardar 0 rebentava a
    chave estrangeira -- não existe nenhum local com id 0."""
    try:
        n = int(v)
    except (TypeError, ValueError):
        return None
    return n if n > 0 else None


CAMPOS_BOBINE = ["filamento_id", "etiqueta", "local_id", "peso_liquido_g", "restante_g",
                 "tara_g", "estado", "preco", "moeda", "comprado_em", "comprado_loja",
                 "comprado_url", "aberto_em", "caixa", "na_impressora", "notas"]
CAMPOS_LOCAL = ["nome", "pai_id", "tipo", "notas", "capacidade", "ordem", "aceita"]


class Handler(SimpleHTTPRequestHandler):
    server_version = f"Bobina/{VERSAO}"
    protocol_version = "HTTP/1.1"

    def __init__(self, *a, **kw):
        super().__init__(*a, directory=str(ROOT), **kw)

    def log_message(self, fmt, *args):  # menos ruído no log
        if os.environ.get("BOBINA_VERBOSE"):
            super().log_message(fmt, *args)

    # -------------------------------------------------------------- respostas --
    def _envia(self, corpo: bytes, tipo: str, code: int = 200,
               extra: dict | None = None) -> None:
        aceita = self.headers.get("Accept-Encoding", "")
        if (len(corpo) >= GZIP_MIN and "gzip" in aceita
                and any(tipo.startswith(t) for t in
                        ("text/", "application/json", "application/manifest",
                         "image/svg"))):
            corpo = gzip.compress(corpo, 6)
            extra = {**(extra or {}), "Content-Encoding": "gzip"}
        self.send_response(code)
        self.send_header("Content-Type", tipo)
        self.send_header("Content-Length", str(len(corpo)))
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(corpo)

    def json(self, dados: Any, code: int = 200, extra: dict | None = None) -> None:
        corpo = json.dumps(dados, ensure_ascii=False).encode()
        self._envia(corpo, "application/json; charset=utf-8", code, extra)

    def erro(self, msg: str, code: int = 400) -> None:
        self.json({"erro": msg}, code)

    # ------------------------------------------------------------------ auth --
    def sessao(self) -> dict | None:
        # Atrás do Caddy o Authelia já autenticou o pedido: entra-se sem formulário.
        ident = sso.proxy_identity(self.headers)
        if ident and ident["email"]:
            u = linha("SELECT id,email,criado_em FROM users WHERE email=?", (ident["email"],))
            if u:
                return u
        bruto = self.headers.get("Cookie")
        if not bruto:
            return None
        try:
            c = cookies.SimpleCookie(bruto)
        except Exception:  # noqa: BLE001
            return None
        m = c.get(SESSION_COOKIE)
        return user_da_sessao(m.value) if m else None

    def exige(self) -> dict | None:
        u = self.sessao()
        if not u:
            self.erro("sessão expirada", 401)
            return None
        return u

    def corpo(self) -> dict:
        n = int(self.headers.get("Content-Length") or 0)
        if n <= 0 or n > MAX_BODY:
            return {}
        try:
            return json.loads(self.rfile.read(n).decode("utf-8", "replace")) or {}
        except Exception:  # noqa: BLE001
            return {}

    # ------------------------------------------------------------------ GET --
    def do_GET(self) -> None:  # noqa: N802
        u = urllib.parse.urlparse(self.path)
        caminho, q = u.path, urllib.parse.parse_qs(u.query)

        if caminho == "/api/health":
            return self.json({"ok": True, "app": "bobina", "versao": VERSAO})
        if caminho == "/api/lexicon":
            return self.json(lexicon.payload(),
                             extra={"Cache-Control": "public, max-age=3600"})
        if caminho == "/api/lojas":
            return self.json({"lojas": lojas.LOJAS})

        # ponte do Fatia: autenticada por token, sem cookie e sem CORS no browser
        if caminho == "/api/fatia/filamentos":
            tok = (q.get("token") or [""])[0]
            if not hmac.compare_digest(tok, token_ponte()):
                return self.erro("token inválido", 403)
            d = dono()
            if not d:
                return self.json({"filamentos": []})
            fils = filamentos_para_fatia(d["id"])
            return self.json({"filamentos": fils, "resumo": resumo_para_fatia(fils),
                              "precos_em": precos_vistos_em(d["id"]),
                              "fonte": "bobina", "versao": VERSAO, "em": agora()})

        if caminho == "/api/fatia/gastos":
            tok = (q.get("token") or [""])[0]
            if not hmac.compare_digest(tok, token_ponte()):
                return self.erro("token inválido", 403)
            d = dono()
            if not d:
                return self.json({"gastos": []})
            return self.json({"gastos": [
                {**g, "detalhe": json.loads(g["detalhe"] or "{}")}
                for g in linhas("SELECT id,chave,ref,detalhe,estado,criado_em,anulado_em"
                                " FROM gastos WHERE user_id=? ORDER BY id DESC LIMIT 30",
                                (d["id"],))]})

        if caminho == "/api/auth/me":
            us = self.sessao()
            tem = linha("SELECT COUNT(*) n FROM users")
            return self.json({"user": us, "primeiro_arranque": (tem or {}).get("n", 0) == 0})

        if not caminho.startswith("/api/"):
            if caminho == "/":
                self.path = "/index.html"
            return super().do_GET()

        us = self.exige()
        if not us:
            return
        uid = us["id"]

        if caminho == "/api/imagem":
            alvo = (q.get("u") or [""])[0]
            f = img_local(alvo)
            if not f:
                return self.erro("imagem indisponível", 404)
            tipo = mimetypes.guess_type(f.name)[0] or "application/octet-stream"
            corpo = f.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", tipo)
            self.send_header("Content-Length", str(len(corpo)))
            self.send_header("Cache-Control", "public, max-age=2592000, immutable")
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(corpo)
            return
        if caminho == "/api/inventario":
            return self.json(self._inventario(uid))
        if caminho == "/api/precos":
            fid = int((q.get("filamento_id") or [0])[0] or 0)
            if not fid:
                return self.erro("falta filamento_id")
            if not linha("SELECT 1 FROM filamentos WHERE id=? AND user_id=?", (fid, uid)):
                return self.erro("filamento desconhecido", 404)
            return self.json({"precos": linhas(
                "SELECT * FROM precos WHERE filamento_id=? ORDER BY visto_em DESC LIMIT 400",
                (fid,))})
        if caminho == "/api/lojas/busca":
            termo = (q.get("q") or [""])[0].strip()
            if len(termo) < 2:
                return self.erro("pesquisa demasiado curta")
            alvo = [s for s in (q.get("lojas") or [""])[0].split(",") if s] or None
            try:
                return self.json(lojas.busca(termo, alvo, limite=10))
            except Exception as e:  # noqa: BLE001
                return self.erro(f"lojas indisponíveis: {e}", 502)
        if caminho == "/api/ponte":
            # o endereço sai do Host do próprio pedido: quem abrir a app por
            # outro nome ou noutra porta recebe o endereço certo, em vez de um
            # hostname escrito à mão que só existia numa máquina
            host = self.headers.get("Host") or f"127.0.0.1:{self.server.server_address[1]}"
            return self.json({
                "token": token_ponte(),
                "url": f"http://{host}/api/fatia/filamentos?token={token_ponte()}",
                "ficheiro": str(ficheiro_token()),
            })
        if caminho == "/api/definicoes":
            d = {r["chave"]: r["valor"] for r in
                 linhas("SELECT chave,valor FROM settings WHERE user_id=?", (uid,))}
            fornecedor = d.get("fornecedor") or agente.PADRAO
            # as chaves nunca saem daqui em claro: só "tem/não tem" e os 4 finais
            chaves = {}
            for f, meta in agente.FORNECEDORES.items():
                k = d.get(meta["chave"]) or ""
                chaves[f] = {"nome": meta["nome"], "tem": bool(k),
                             "fim": k[-4:] if k else "",
                             "modelo": d.get(f"modelo_{f}") or agente.MODELOS[f]}
            return self.json({
                "fornecedor": fornecedor,
                "fornecedores": chaves,
                "intervalo_precos_h": int(d.get("intervalo_precos_h") or INTERVALO_PADRAO_H),
                "preferencias": prefs_de(uid),
            })
        if caminho == "/api/agente/planos":
            return self.json({"planos": linhas(
                "SELECT id,instrucoes,estado,criado_em,aplicado_em,plano FROM planos"
                " WHERE user_id=? ORDER BY id DESC LIMIT 20", (uid,))})
        if caminho == "/api/export":
            return self.json({
                "app": "bobina", "versao": VERSAO, "exportado_em": agora(),
                "locais": linhas("SELECT * FROM locais WHERE user_id=?", (uid,)),
                "filamentos": linhas("SELECT * FROM filamentos WHERE user_id=?", (uid,)),
                "bobines": linhas("SELECT * FROM bobines WHERE user_id=?", (uid,)),
                "precos": linhas(
                    "SELECT p.* FROM precos p JOIN filamentos f ON f.id=p.filamento_id"
                    " WHERE f.user_id=?", (uid,)),
            }, extra={"Content-Disposition":
                      f'attachment; filename="bobina-{time.strftime("%Y%m%d")}.json"'})
        return self.erro("rota desconhecida", 404)

    def do_HEAD(self) -> None:  # noqa: N802
        if urllib.parse.urlparse(self.path).path == "/api/health":
            return self.json({"ok": True})
        return super().do_HEAD()

    def _inventario(self, uid: int) -> dict:
        fs = linhas("SELECT * FROM filamentos WHERE user_id=?", (uid,))
        bs = linhas("SELECT * FROM bobines WHERE user_id=?", (uid,))
        # último preço por loja de cada filamento, numa consulta só
        melhores = linhas(
            "SELECT p.filamento_id, p.loja, p.preco, p.preco_kg, p.url, p.titulo,"
            " p.stock, p.visto_em FROM precos p JOIN ("
            "  SELECT filamento_id, loja, MAX(visto_em) v FROM precos"
            "  GROUP BY filamento_id, loja) m"
            " ON m.filamento_id=p.filamento_id AND m.loja=p.loja AND m.v=p.visto_em"
            " JOIN filamentos f ON f.id=p.filamento_id WHERE f.user_id=?", (uid,))
        por_fil: dict[int, list[dict]] = {}
        for m in melhores:
            por_fil.setdefault(m["filamento_id"], []).append(m)
        return {
            "locais": linhas("SELECT * FROM locais WHERE user_id=? ORDER BY ordem,nome",
                             (uid,)),
            "filamentos": fs,
            "bobines": bs,
            "precos": por_fil,
            "lojas": lojas.LOJAS,
            "versao": VERSAO,
            "mudanca": self._ultima_mudanca(uid),
        }

    def _ultima_mudanca(self, uid: int) -> dict | None:
        """O retrato da última mudança ainda em vigor: de onde veio cada bobine
        e que contentores havia. A aba Arrumar usa-o como histórico."""
        for p in linhas("SELECT id, plano, criado_em FROM planos WHERE user_id=?"
                        " AND estado='aplicado' AND instrucoes LIKE 'mudança%'"
                        " ORDER BY id DESC LIMIT 1", (uid,)):
            retrato = json.loads(p["plano"])
            return {"id": p["id"], "em": p["criado_em"], "antes": retrato.get("antes", {}),
                    "locais": retrato.get("locais", [])}
        return None

    # ----------------------------------------------------------- POST/PATCH --
    def do_POST(self) -> None:  # noqa: N802
        self._escreve("POST")

    def do_PATCH(self) -> None:  # noqa: N802
        self._escreve("PATCH")

    def do_DELETE(self) -> None:  # noqa: N802
        self._escreve("DELETE")

    def _escreve(self, metodo: str) -> None:
        """Nunca deixar uma excepção matar a ligação.

        Um `local_id` a 0 rebentava o FOREIGN KEY, a excepção subia, e o browser
        recebia uma resposta vazia: o diálogo de guardar ficava aberto, sem erro
        nenhum à vista, e só um refresh à página o tirava de lá. Erros têm de
        chegar como texto que se leia."""
        try:
            self._escreve_impl(metodo)
        except Exception as e:  # noqa: BLE001
            import traceback
            traceback.print_exc()
            try:
                self.erro(f"não consegui guardar: {type(e).__name__}: {e}"[:300], 500)
            except Exception:  # noqa: BLE001 - já não há resposta possível
                pass

    def _escreve_impl(self, metodo: str) -> None:
        u = urllib.parse.urlparse(self.path)
        caminho, q = u.path, urllib.parse.parse_qs(u.query)
        corpo = self.corpo()

        if caminho == "/api/auth/register":
            email = (corpo.get("email") or "").strip().lower()
            pw = corpo.get("password") or ""
            if not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", email):
                return self.erro("email inválido")
            if len(pw) < 8:
                return self.erro("password com pelo menos 8 caracteres")
            n = (linha("SELECT COUNT(*) n FROM users") or {}).get("n", 0)
            if n and not self.sessao():
                return self.erro("registo fechado", 403)
            if linha("SELECT 1 FROM users WHERE email=?", (email,)):
                return self.erro("email já registado")
            uid = cria_user(email, pw)
            tok = nova_sessao(uid)
            return self.json({"ok": True}, extra=self._cookie(tok))

        if caminho == "/api/auth/login":
            # Login único: utilizador ou email + a password do Authelia; a password local
            # antiga só vale se o Authelia estiver em baixo. (O campo chama-se «email» por
            # compatibilidade, mas aceita o utilizador.)
            quem = str(corpo.get("email") or "").strip()
            ip = (self.headers.get("X-Forwarded-For") or "").split(",")[0].strip() or self.client_address[0]
            estado, ident = sso.check_login(quem, corpo.get("password") or "", ip)
            us = None
            if estado == "ok" and ident and ident["email"]:
                us = linha("SELECT * FROM users WHERE email=?", (ident["email"],))
            elif estado == "down":
                alvo = sso.OWNER["email"] if sso.alias_username(quem) == sso.OWNER["username"] else quem
                us = verifica_user(alvo, corpo.get("password") or "")
            if not us:
                return self.erro("credenciais inválidas", 401)
            tok = nova_sessao(us["id"])
            return self.json({"ok": True}, extra=self._cookie(tok))

        if caminho == "/api/auth/logout":
            bruto = self.headers.get("Cookie")
            if bruto:
                c = cookies.SimpleCookie(bruto)
                if c.get(SESSION_COOKIE):
                    executa("DELETE FROM sessions WHERE token=?", (c[SESSION_COOKIE].value,))
            return self.json({"ok": True}, extra={
                "Set-Cookie": f"{SESSION_COOKIE}=; Path=/; Max-Age=0; HttpOnly; SameSite=Lax"})

        # ---- ponte do Fatia: dar baixa do que a impressão gastou ----
        # Fica ANTES do exige() porque o Fatia pede isto de servidor para
        # servidor, com o token da ponte: não tem cookie de sessão nenhum.
        if caminho in ("/api/fatia/gastar", "/api/fatia/gastar/anular"):
            tok = str(corpo.get("token") or (q.get("token") or [""])[0])
            if not hmac.compare_digest(tok, token_ponte()):
                return self.erro("token inválido", 403)
            d = dono()
            if not d:
                return self.erro("ainda não há utilizador nesta máquina", 404)
            if caminho.endswith("/anular"):
                r = self._gasto_anular(d["id"], str(corpo.get("chave") or ""), agora())
            else:
                r = self._gastar(d["id"], corpo, agora())
            return self.erro(r["erro"]) if "erro" in r else self.json(r)

        # O Fatia também mostra que filamento está montado e deixa trocar esse
        # sinal sem abrir o Bobina. A regra é a mesma do cartão daqui: se já há
        # alguma bobine montada desse filamento, tira-as todas; se não há, monta
        # a que está mais perto de acabar.
        if caminho == "/api/fatia/impressora" and metodo == "POST":
            tok = str(corpo.get("token") or (q.get("token") or [""])[0])
            if not hmac.compare_digest(tok, token_ponte()):
                return self.erro("token inválido", 403)
            d = dono()
            if not d:
                return self.erro("ainda não há utilizador nesta máquina", 404)
            fid = int(corpo.get("filamento_id") or 0)
            if not linha("SELECT 1 FROM filamentos WHERE id=? AND user_id=?", (fid, d["id"])):
                return self.erro("filamento desconhecido", 404)
            bs = linhas("SELECT * FROM bobines WHERE filamento_id=? AND user_id=?"
                        " AND estado!='arquivado'", (fid, d["id"]))
            ligadas = [b for b in bs if int(b["na_impressora"] or 0)]
            mudadas: list[int] = []
            t = agora()
            if ligadas:
                for b in ligadas:
                    executa("UPDATE bobines SET na_impressora=0, actualizado_em=?"
                            " WHERE id=? AND user_id=?", (t, b["id"], d["id"]))
                    mudadas.append(b["id"])
                return self.json({"ok": True, "estado": "fora", "bobines": mudadas})
            uteis = [b for b in bs if b["estado"] != "vazio"]
            alvo = sorted(uteis or bs, key=lambda b: (
                float(b["restante_g"] or 0), int(b["criado_em"] or 0), int(b["id"])
            ))[:1]
            if not alvo:
                return self.erro("sem bobines desse filamento")
            executa("UPDATE bobines SET na_impressora=1, actualizado_em=?"
                    " WHERE id=? AND user_id=?", (t, alvo[0]["id"], d["id"]))
            return self.json({"ok": True, "estado": "na_impressora",
                              "bobines": [alvo[0]["id"]]})

        us = self.exige()
        if not us:
            return
        uid = us["id"]
        t = agora()

        # ---- locais ----
        if caminho == "/api/locais" and metodo == "POST":
            campos = {k: corpo.get(k) for k in CAMPOS_LOCAL if k in corpo}
            if isinstance(campos.get("aceita"), dict):
                campos["aceita"] = json.dumps(campos["aceita"], ensure_ascii=False)
            if not (campos.get("nome") or "").strip():
                return self.erro("o local precisa de nome")
            if campos.get("pai_id") and not linha(
                    "SELECT 1 FROM locais WHERE id=? AND user_id=?", (campos["pai_id"], uid)):
                return self.erro("esse local não existe")
            cols = ["user_id", "criado_em"] + list(campos)
            vals = [uid, t] + [campos[k] for k in campos]
            nid = executa(f"INSERT INTO locais({','.join(cols)})"
                          f" VALUES({','.join('?' * len(cols))})", tuple(vals))
            return self.json({"ok": True, "id": nid})
        m = re.match(r"^/api/locais/(\d+)$", caminho)
        if m:
            lid = int(m.group(1))
            if not linha("SELECT 1 FROM locais WHERE id=? AND user_id=?", (lid, uid)):
                return self.erro("local desconhecido", 404)
            if metodo == "DELETE":
                executa("DELETE FROM locais WHERE id=? AND user_id=?", (lid, uid))
                return self.json({"ok": True})
            campos = {k: corpo[k] for k in CAMPOS_LOCAL if k in corpo}
            if isinstance(campos.get("aceita"), dict):
                campos["aceita"] = json.dumps(campos["aceita"], ensure_ascii=False)
            if "pai_id" in campos:
                bruto = campos["pai_id"]
                pai = int(bruto) if str(bruto or "").strip() not in ("", "0", "None") else None
                problema = valida_pai(uid, lid, pai)
                if problema:
                    return self.erro(problema)
                campos["pai_id"] = pai
            if campos:
                executa(f"UPDATE locais SET {','.join(f'{k}=?' for k in campos)}"
                        " WHERE id=? AND user_id=?", (*campos.values(), lid, uid))
            return self.json({"ok": True})

        # ---- filamentos ----
        if caminho == "/api/filamentos" and metodo == "POST":
            campos = {k: corpo[k] for k in CAMPOS_FILAMENTO if k in corpo}
            if not any((campos.get(k) or "") for k in ("marca", "material", "cor")):
                return self.erro("dá-lhe pelo menos marca, material ou cor")
            cols = ["user_id", "criado_em", "actualizado_em"] + list(campos)
            vals = [uid, t, t] + [campos[k] for k in campos]
            nid = executa(f"INSERT INTO filamentos({','.join(cols)})"
                          f" VALUES({','.join('?' * len(cols))})", tuple(vals))
            return self.json({"ok": True, "id": nid})
        m = re.match(r"^/api/filamentos/(\d+)$", caminho)
        if m:
            fid = int(m.group(1))
            if not linha("SELECT 1 FROM filamentos WHERE id=? AND user_id=?", (fid, uid)):
                return self.erro("filamento desconhecido", 404)
            if metodo == "DELETE":
                executa("DELETE FROM filamentos WHERE id=? AND user_id=?", (fid, uid))
                return self.json({"ok": True})
            campos = {k: corpo[k] for k in CAMPOS_FILAMENTO if k in corpo}
            arrastadas = 0
            if "peso_g" in campos:
                antes = linha("SELECT peso_g FROM filamentos WHERE id=? AND user_id=?",
                              (fid, uid)) or {}
                velho, novo_peso = float(antes.get("peso_g") or 0), float(campos["peso_g"] or 0)
                if novo_peso > 0 and velho > 0 and velho != novo_peso:
                    # Corrigir 1000 para 750 num filamento tem de corrigir as
                    # bobines dele. Só as que ainda estavam no peso antigo: uma
                    # que já tenha sido pesada à mão é dado real e não se toca --
                    # apenas se apara o restante ao que a bobine comporta.
                    arrastadas = altera(
                        "UPDATE bobines SET peso_liquido_g=?, actualizado_em=?"
                        " WHERE filamento_id=? AND user_id=? AND peso_liquido_g=?",
                        (novo_peso, t, fid, uid, velho))
                    executa("UPDATE bobines SET restante_g=peso_liquido_g"
                            " WHERE filamento_id=? AND user_id=? AND restante_g>peso_liquido_g",
                            (fid, uid))
            if campos:
                executa(f"UPDATE filamentos SET {','.join(f'{k}=?' for k in campos)},"
                        " actualizado_em=? WHERE id=? AND user_id=?",
                        (*campos.values(), t, fid, uid))
            return self.json({"ok": True, "bobines_ajustadas": arrastadas})
        m = re.match(r"^/api/filamentos/(\d+)/juntar$", caminho)
        if m and metodo == "POST":
            origem = int(m.group(1))
            destino = int(corpo.get("destino_id") or 0)
            if origem == destino:
                return self.erro("são o mesmo filamento")
            for x in (origem, destino):
                if not linha("SELECT 1 FROM filamentos WHERE id=? AND user_id=?", (x, uid)):
                    return self.erro("filamento desconhecido", 404)
            # as bobines e o histórico de preços passam para o destino; a cada
            # bobine o SEU peso e o SEU preço vão com ela, por isso o €/kg não muda
            n = altera("UPDATE bobines SET filamento_id=?, actualizado_em=?"
                       " WHERE filamento_id=? AND user_id=?", (destino, t, origem, uid))
            altera("UPDATE precos SET filamento_id=? WHERE filamento_id=?", (destino, origem))
            executa("DELETE FROM filamentos WHERE id=? AND user_id=?", (origem, uid))
            return self.json({"ok": True, "bobines_movidas": n, "destino_id": destino})

        m = re.match(r"^/api/filamentos/(\d+)/precos$", caminho)
        if m and metodo == "POST":
            return self.json(actualiza_precos(int(m.group(1)), uid))

        if caminho == "/api/lojas/produto" and metodo == "POST":
            try:
                return self.json({"produto": lojas.produto_por_url(corpo.get("url") or "")})
            except ValueError as e:
                return self.erro(str(e))
            except Exception as e:  # noqa: BLE001
                return self.erro(f"não consegui ler esse produto: {e}", 502)

        # ---- bobines ----
        if caminho == "/api/bobines" and metodo == "POST":
            campos = {k: corpo[k] for k in CAMPOS_BOBINE if k in corpo}
            if "local_id" in campos:
                campos["local_id"] = _local_ou_nada(campos["local_id"])
            fid = int(campos.get("filamento_id") or 0)
            f = linha("SELECT peso_g FROM filamentos WHERE id=? AND user_id=?", (fid, uid))
            if not f:
                return self.erro("essa bobine tem de apontar para um filamento teu")
            # Sem isto a coluna caía no seu DEFAULT de 1000 g e uma bobine de um
            # filamento de 750 g nascia com 1000 g -- o "restante" ficava a mentir
            # desde o primeiro dia. O peso do filamento é que manda.
            campos.setdefault("peso_liquido_g", float(f["peso_g"] or 1000))
            campos.setdefault("restante_g", float(campos["peso_liquido_g"]))
            campos["restante_g"] = _apara(campos["restante_g"], campos["peso_liquido_g"])
            campos["estado"] = _estado_pelo_peso(
                campos.get("estado", "selado"), campos["restante_g"], campos["peso_liquido_g"])
            cols = ["user_id", "criado_em", "actualizado_em"] + list(campos)
            vals = [uid, t, t] + [campos[k] for k in campos]
            nid = executa(f"INSERT INTO bobines({','.join(cols)})"
                          f" VALUES({','.join('?' * len(cols))})", tuple(vals))
            return self.json({"ok": True, "id": nid})
        m = re.match(r"^/api/bobines/(\d+)$", caminho)
        if m:
            bid = int(m.group(1))
            if not linha("SELECT 1 FROM bobines WHERE id=? AND user_id=?", (bid, uid)):
                return self.erro("bobine desconhecida", 404)
            if metodo == "DELETE":
                executa("DELETE FROM bobines WHERE id=? AND user_id=?", (bid, uid))
                return self.json({"ok": True})
            campos = {k: corpo[k] for k in CAMPOS_BOBINE if k in corpo}
            if "local_id" in campos:
                campos["local_id"] = _local_ou_nada(campos["local_id"])
            if "restante_g" in campos or "peso_liquido_g" in campos:
                b = linha("SELECT peso_liquido_g, restante_g FROM bobines"
                          " WHERE id=? AND user_id=?", (bid, uid)) or {}
                peso = float(campos.get("peso_liquido_g", b.get("peso_liquido_g")) or 0)
                rest = float(campos.get("restante_g", b.get("restante_g")) or 0)
                campos["restante_g"] = _apara(rest, peso)
                estado_actual = campos.get("estado", (b.get("estado") or "selado"))
                campos["estado"] = _estado_pelo_peso(estado_actual, campos["restante_g"], peso)
            if campos:
                executa(f"UPDATE bobines SET {','.join(f'{k}=?' for k in campos)},"
                        " actualizado_em=? WHERE id=? AND user_id=?",
                        (*campos.values(), t, bid, uid))
            return self.json({"ok": True})

        # ---- definições ----
        if caminho == "/api/definicoes" and metodo == "PATCH":
            if "preferencias" in corpo and isinstance(corpo["preferencias"], dict):
                novas = {k: corpo["preferencias"].get(k, v)
                         for k, v in prefs_de(uid).items()}
                executa("INSERT INTO settings(user_id,chave,valor) VALUES(?,?,?)"
                        " ON CONFLICT(user_id,chave) DO UPDATE SET valor=excluded.valor",
                        (uid, "preferencias", json.dumps(novas, ensure_ascii=False)))
            permitidas = ["fornecedor", "intervalo_precos_h"]
            permitidas += [m["chave"] for m in agente.FORNECEDORES.values()]
            permitidas += [f"modelo_{f}" for f in agente.FORNECEDORES]
            for chave in permitidas:
                if chave in corpo:
                    executa("INSERT INTO settings(user_id,chave,valor) VALUES(?,?,?)"
                            " ON CONFLICT(user_id,chave) DO UPDATE SET valor=excluded.valor",
                            (uid, chave, str(corpo[chave])))
            return self.json({"ok": True})

        # ---- agente de arrumação ----
        if caminho == "/api/agente/plano" and metodo == "POST":
            return self.json(self._plano(uid, corpo, t))
        if caminho == "/api/agente/aplicar" and metodo == "POST":
            return self.json(self._aplicar(uid, int(corpo.get("plano_id") or 0), t))
        if caminho == "/api/agente/anular" and metodo == "POST":
            return self.json(self._anular(uid, int(corpo.get("plano_id") or 0)))

        # ---- aba Arrumar ----
        if caminho == "/api/arrumar" and metodo == "POST":
            return self.json(self._arrumar(uid, corpo, t))
        if caminho == "/api/mudanca" and metodo == "POST":
            return self.json(self._mudanca(uid, corpo, t))

        # ---- adicionar a partir de um resultado de loja, num pedido só ----
        if caminho == "/api/adicionar" and metodo == "POST":
            return self.json(self._adicionar(uid, corpo, t))

        return self.erro("rota desconhecida", 404)

    def _adicionar(self, uid: int, corpo: dict, t: int) -> dict:
        """Cria (ou reaproveita) o filamento e junta-lhe N bobines de uma vez.

        É isto que faz o "adicionar" ser um clique: o cartão da loja traz marca,
        material, cor, peso, preço e URL já preenchidos e daqui sai tudo gravado."""
        f = corpo.get("filamento") or {}
        fid = int(corpo.get("filamento_id") or 0)
        juntou = None
        if not fid:
            # já existe um igual? a comparação é por significado, não por letras
            existente = filamento_igual(uid, f)
            if existente:
                fid = existente["id"]
                juntou = " ".join(x for x in (existente["marca"], existente["material"],
                                              existente["cor"]) if x)
            else:
                campos = {k: f[k] for k in CAMPOS_FILAMENTO if k in f}
                cols = ["user_id", "criado_em", "actualizado_em"] + list(campos)
                vals = [uid, t, t] + [campos[k] for k in campos]
                fid = executa(f"INSERT INTO filamentos({','.join(cols)})"
                              f" VALUES({','.join('?' * len(cols))})", tuple(vals))
        # puxar a foto já, enquanto se sabe que o endereço é bom
        if (f.get("imagem") or "").strip():
            try:
                img_local(f["imagem"])
            except Exception:  # noqa: BLE001 - foto é um extra, não trava nada
                pass
        quantas = max(1, min(int(corpo.get("quantidade") or 1), 50))
        b = corpo.get("bobine") or {}
        peso = float(b.get("peso_liquido_g") or f.get("peso_g") or 1000)
        ids = []
        for _ in range(quantas):
            campos = {k: b[k] for k in CAMPOS_BOBINE if k in b}
            rest = _apara(b.get("restante_g") if b.get("restante_g") is not None else peso, peso)
            campos.update({"filamento_id": fid, "peso_liquido_g": peso, "restante_g": rest,
                           "estado": _estado_pelo_peso(
                               campos.get("estado") or b.get("estado") or "selado", rest, peso)})
            cols = ["user_id", "criado_em", "actualizado_em"] + list(campos)
            vals = [uid, t, t] + [campos[k] for k in campos]
            ids.append(executa(f"INSERT INTO bobines({','.join(cols)})"
                               f" VALUES({','.join('?' * len(cols))})", tuple(vals)))
        n = linha("SELECT COUNT(*) n FROM bobines WHERE filamento_id=? AND user_id=?",
                  (fid, uid))
        return {"ok": True, "filamento_id": fid, "bobines": ids,
                "juntou": juntou, "total_bobines": (n or {}).get("n", len(ids))}

    # ------------------------------------------------------ agente (preview) --
    def _plano(self, uid: int, corpo: dict, t: int) -> dict:
        d = {r["chave"]: r["valor"] for r in
             linhas("SELECT chave,valor FROM settings WHERE user_id=?", (uid,))}
        fornecedor = str(corpo.get("fornecedor") or d.get("fornecedor") or agente.PADRAO)
        if fornecedor not in agente.FORNECEDORES:
            fornecedor = agente.PADRAO
        meta = agente.FORNECEDORES[fornecedor]
        api_key = d.get(meta["chave"]) or ""
        if not api_key and fornecedor == "anthropic":
            api_key = os.environ.get("ANTHROPIC_API_KEY") or ""
        if not api_key:
            return {"erro": f"Põe a tua chave do {meta['nome']} em Definições para usar o agente."}
        inv = self._inventario(uid)
        instrucoes = str(corpo.get("instrucoes") or "")
        ok, r = agente.pede_plano(api_key, inv["locais"], inv["filamentos"],
                                  inv["bobines"], instrucoes,
                                  d.get(f"modelo_{fornecedor}") or agente.MODELOS[fornecedor],
                                  fornecedor)
        if not ok:
            return {"erro": r}
        pid = executa("INSERT INTO planos(user_id,instrucoes,plano,estado,criado_em)"
                      " VALUES(?,?,?,?,?)",
                      (uid, instrucoes, json.dumps(r, ensure_ascii=False), "proposto", t))
        # nada foi escrito no inventário: isto é só a proposta
        return {"ok": True, "plano_id": pid, "plano": r}

    # ------------------------------------------------------- agente (apply) --
    def _arrumar(self, uid: int, corpo: dict, t: int) -> dict:
        """Mover várias bobines de uma vez (arrastar uma, ou "pôr todas onde é
        sugerido"). `local_id` nulo devolve a bobine ao monte do "por arrumar".
        Valida-se tudo antes de escrever: ou entram todas, ou nenhuma."""
        movs = corpo.get("movimentos")
        if not isinstance(movs, list) or not movs:
            return {"erro": "nada para mover"}
        meus_locais = {r["id"] for r in linhas("SELECT id FROM locais WHERE user_id=?", (uid,))}
        minhas = {r["id"] for r in linhas("SELECT id FROM bobines WHERE user_id=?", (uid,))}
        pares = []
        for m in movs:
            bid, lid = int(m.get("bobine_id") or 0), _local_ou_nada(m.get("local_id"))
            if bid not in minhas:
                return {"erro": f"bobine {bid} desconhecida"}
            if lid is not None and lid not in meus_locais:
                return {"erro": "esse contentor já não existe"}
            pares.append((lid, t, bid, uid))
        with DB_LOCK:
            DB.executemany("UPDATE bobines SET local_id=?, actualizado_em=?"
                           " WHERE id=? AND user_id=?", pares)
            DB.commit()
        return {"ok": True, "movidas": len(pares)}

    def _mudanca(self, uid: int, corpo: dict, t: int) -> dict:
        """Começar a arrumar do zero: as bobines voltam ao monte e, se se pedir,
        os contentores antigos desaparecem. Fica um retrato do ANTES na tabela
        `planos` -- é o histórico (onde estava cada bobine, que regras tinha cada
        contentor) e é o que deixa o Anular repor tudo."""
        manter_imp = bool(corpo.get("manter_impressoras", True))
        apagar = bool(corpo.get("apagar_locais", False))
        locais = {l["id"]: l for l in linhas("SELECT * FROM locais WHERE user_id=?", (uid,))}

        def na_impressora(lid) -> bool:
            visto = set()
            while lid and lid in locais and lid not in visto:
                visto.add(lid)
                if locais[lid]["tipo"] == "impressora":
                    return True
                lid = locais[lid]["pai_id"]
            return False

        antes, movidos, ficam = {}, [], set()
        for b in linhas("SELECT id, local_id FROM bobines WHERE user_id=?", (uid,)):
            if not b["local_id"]:
                continue
            antes[b["id"]] = _caminho_local(b["local_id"], locais)
            if manter_imp and na_impressora(b["local_id"]):
                ficam.add(b["local_id"])
                continue
            movidos.append({"bobine_id": b["id"], "local_id": b["local_id"]})
        # um contentor que ainda guarda bobines não se apaga, nem os que o contêm;
        # com as impressoras mantidas, também elas ficam, mesmo vazias
        presos = set()
        for lid in ficam | ({i for i in locais if na_impressora(i)} if manter_imp else set()):
            while lid and lid in locais and lid not in presos:
                presos.add(lid)
                lid = locais[lid]["pai_id"]
        apagados = [l for i, l in locais.items() if apagar and i not in presos]
        with DB_LOCK:
            DB.executemany("UPDATE bobines SET local_id=NULL, actualizado_em=?"
                           " WHERE id=? AND user_id=?",
                           [(t, m["bobine_id"], uid) for m in movidos])
            DB.executemany("DELETE FROM locais WHERE id=? AND user_id=?",
                           [(l["id"], uid) for l in apagados])
            DB.commit()
        retrato = {"tipo": "mudanca", "antes": antes,
                   "locais": [{"nome": _caminho_local(i, locais), "tipo": l["tipo"],
                               "capacidade": l["capacidade"], "aceita": l.get("aceita") or ""}
                              for i, l in locais.items()]}
        pid = executa("INSERT INTO planos(user_id,instrucoes,plano,reversao,estado,criado_em,"
                      "aplicado_em) VALUES(?,?,?,?,?,?,?)",
                      (uid, "mudança — tudo de volta ao monte",
                       json.dumps(retrato, ensure_ascii=False),
                       json.dumps({"movidos": movidos, "apagados": apagados},
                                  ensure_ascii=False), "aplicado", t, t))
        return {"ok": True, "plano_id": pid, "soltas": len(movidos),
                "apagados": len(apagados), "ficaram": len(antes) - len(movidos)}

    def _aplicar(self, uid: int, pid: int, t: int) -> dict:
        p = linha("SELECT * FROM planos WHERE id=? AND user_id=?", (pid, uid))
        if not p:
            return {"erro": "plano desconhecido"}
        if p["estado"] == "aplicado":
            return {"erro": "esse plano já foi aplicado"}
        plano = json.loads(p["plano"])
        locais = linhas("SELECT * FROM locais WHERE user_id=?", (uid,))
        por_nome = {(l["nome"] or "").strip().lower(): l["id"] for l in locais}
        reversao: dict = {"criados": [], "renomeados": [], "movidos": []}
        feito = {"criados": 0, "renomeados": 0, "movidos": 0}
        saltados: list[str] = []

        for novo in plano.get("locais_novos", []):
            nome = str(novo.get("nome") or "").strip()
            if not nome or nome.lower() in por_nome:
                continue
            pai = str(novo.get("pai") or "").strip().lower()
            nid = executa("INSERT INTO locais(user_id,nome,pai_id,tipo,capacidade,"
                          "criado_em) VALUES(?,?,?,?,?,?)",
                          (uid, nome, por_nome.get(pai), str(novo.get("tipo") or "prateleira"),
                           int(novo.get("capacidade") or 0), t))
            por_nome[nome.lower()] = nid
            reversao["criados"].append(nid)
            feito["criados"] += 1

        for ren in plano.get("locais_renomear", []):
            lid = int(ren.get("id") or 0)
            nome_novo = str(ren.get("nome_novo") or "").strip()
            antigo = linha("SELECT nome FROM locais WHERE id=? AND user_id=?", (lid, uid))
            if not antigo or not nome_novo:
                saltados.append(f"renomear local {lid}: não existe")
                continue
            executa("UPDATE locais SET nome=? WHERE id=? AND user_id=?", (nome_novo, lid, uid))
            reversao["renomeados"].append({"id": lid, "nome": antigo["nome"]})
            por_nome.pop((antigo["nome"] or "").strip().lower(), None)
            por_nome[nome_novo.lower()] = lid
            feito["renomeados"] += 1

        for mov in plano.get("movimentos", []):
            bid = int(mov.get("bobine_id") or 0)
            destino = por_nome.get(str(mov.get("para") or "").strip().lower())
            b = linha("SELECT local_id FROM bobines WHERE id=? AND user_id=?", (bid, uid))
            if not b:
                saltados.append(f"bobine {bid}: não existe")
                continue
            if destino is None:
                saltados.append(f"bobine {bid}: local \"{mov.get('para')}\" não existe")
                continue
            executa("UPDATE bobines SET local_id=?, actualizado_em=? WHERE id=? AND user_id=?",
                    (destino, t, bid, uid))
            reversao["movidos"].append({"bobine_id": bid, "local_id": b["local_id"]})
            feito["movidos"] += 1

        executa("UPDATE planos SET estado='aplicado', aplicado_em=?, reversao=? WHERE id=?",
                (t, json.dumps(reversao, ensure_ascii=False), pid))
        return {"ok": True, "feito": feito, "saltados": saltados}

    def _anular(self, uid: int, pid: int) -> dict:
        p = linha("SELECT * FROM planos WHERE id=? AND user_id=?", (pid, uid))
        if not p or p["estado"] != "aplicado":
            return {"erro": "só se anula um plano que tenha sido aplicado"}
        rev = json.loads(p["reversao"] or "{}")
        t = agora()
        # uma mudança pode ter apagado contentores: voltam com o mesmo id (o
        # AUTOINCREMENT nunca o reaproveita), e só depois se lhes liga o pai
        apagados = rev.get("apagados", [])
        for l in apagados:
            if not linha("SELECT 1 FROM locais WHERE id=?", (l["id"],)):
                executa("INSERT INTO locais(id,user_id,nome,pai_id,tipo,notas,capacidade,"
                        "aceita,ordem,criado_em) VALUES(?,?,?,NULL,?,?,?,?,?,?)",
                        (l["id"], uid, l["nome"], l.get("tipo"), l.get("notas") or "",
                         l.get("capacidade") or 0, l.get("aceita") or "",
                         l.get("ordem") or 0, l.get("criado_em") or t))
        for l in apagados:
            if l.get("pai_id") and linha("SELECT 1 FROM locais WHERE id=? AND user_id=?",
                                         (l["pai_id"], uid)):
                executa("UPDATE locais SET pai_id=? WHERE id=? AND user_id=?",
                        (l["pai_id"], l["id"], uid))
        for m in rev.get("movidos", []):
            executa("UPDATE bobines SET local_id=?, actualizado_em=? WHERE id=? AND user_id=?",
                    (m.get("local_id"), t, m["bobine_id"], uid))
        for r in rev.get("renomeados", []):
            executa("UPDATE locais SET nome=? WHERE id=? AND user_id=?",
                    (r["nome"], r["id"], uid))
        # locais criados só desaparecem se ficaram vazios — nunca levar bobines à frente
        presos = []
        for lid in rev.get("criados", []):
            n = linha("SELECT COUNT(*) n FROM bobines WHERE local_id=?", (lid,))
            if (n or {}).get("n", 0):
                presos.append(lid)
                continue
            executa("DELETE FROM locais WHERE id=? AND user_id=?", (lid, uid))
        executa("UPDATE planos SET estado='anulado' WHERE id=?", (pid,))
        return {"ok": True, "locais_mantidos": presos}

    # ------------------------------------------------ baixas vindas do Fatia --

    def _gastar(self, uid: int, corpo: dict, t: int) -> dict:
        """Tira das bobines o que a impressão gastou.

        Três decisões que não são óbvias:

        - **idempotente pela `chave`**: o Fatia manda a mesma chave enquanto for
          a mesma baixa do mesmo trabalho. Sem isto, carregar duas vezes no
          botão (ou um refresh a meio) gastava a bobine duas vezes, e isso não
          se desfaz sozinho.
        - **guarda o restante anterior**, bobine a bobine, em `detalhe`. É o que
          o anular usa; recalcular "somando de volta" mentia assim que o
          `_apara` tivesse cortado alguma coisa.
        - **uma bobine que estava selada passa a aberta** e leva a data de hoje
          no `aberto_em` -- gastou-se dela, portanto foi aberta. O
          `_estado_pelo_peso()` já dizia o mesmo; aqui só se lhe junta a data.
        """
        chave = str(corpo.get("chave") or "").strip()
        if not chave:
            return {"erro": "sem chave não há como evitar dar a mesma baixa duas vezes"}
        ja = linha("SELECT * FROM gastos WHERE user_id=? AND chave=?", (uid, chave))
        if ja and ja["estado"] == "aplicado":
            d = json.loads(ja["detalhe"] or "{}")
            return {"ok": True, "repetido": True, "id": ja["id"],
                    "consumos": d.get("consumos", [])}

        # somam-se os pedidos da mesma bobine: duas mesas podem gastar da mesma
        pedidos: dict[int, float] = {}
        for c in (corpo.get("consumos") or []):
            try:
                bid, g = int(c.get("bobine_id") or 0), float(c.get("gramas") or 0)
            except (TypeError, ValueError):
                continue
            if bid > 0 and g > 0:
                pedidos[bid] = pedidos.get(bid, 0.0) + g
        if not pedidos:
            return {"erro": "não veio nada para gastar"}

        hoje = time.strftime("%Y-%m-%d")
        consumos, avisos = [], []
        for bid, g in pedidos.items():
            b = linha("SELECT * FROM bobines WHERE id=? AND user_id=?", (bid, uid))
            if not b:
                avisos.append(f"bobine #{bid} desconhecida — ficou por gastar")
                continue
            antes = float(b["restante_g"] or 0)
            peso = float(b["peso_liquido_g"] or 0)
            depois = _apara(antes - g, peso)
            estado = _estado_pelo_peso(b["estado"] or "selado", depois, peso)
            aberto = b["aberto_em"] or ""
            campos = {"restante_g": depois, "estado": estado}
            if estado == "aberto" and not aberto:
                campos["aberto_em"] = hoje
            executa(f"UPDATE bobines SET {','.join(f'{k}=?' for k in campos)},"
                    " actualizado_em=? WHERE id=? AND user_id=?",
                    (*campos.values(), t, bid, uid))
            if antes + 0.5 < g:
                avisos.append(f"a bobine #{bid} só tinha {round(antes)} g "
                              f"dos {round(g)} g que se gastaram dela")
            consumos.append({"bobine_id": bid, "filamento_id": b["filamento_id"],
                             "gramas": round(g, 1), "antes": round(antes, 1),
                             "depois": round(depois, 1),
                             "estado_antes": b["estado"] or "", "estado_depois": estado,
                             "aberto_em_antes": aberto})
        if not consumos:
            return {"erro": "nenhuma das bobines indicadas é tua"}

        detalhe = json.dumps({"ref": str(corpo.get("ref") or "")[:200], "consumos": consumos})
        if ja:      # a mesma chave tinha sido anulada: volta a valer
            executa("UPDATE gastos SET detalhe=?, estado='aplicado', criado_em=?,"
                    " anulado_em=0 WHERE id=?", (detalhe, t, ja["id"]))
            gid = ja["id"]
        else:
            gid = executa("INSERT INTO gastos(user_id,chave,ref,origem,detalhe,estado,criado_em)"
                          " VALUES(?,?,?,'fatia',?,'aplicado',?)",
                          (uid, chave, str(corpo.get("ref") or "")[:200], detalhe, t))
        return {"ok": True, "id": gid, "consumos": consumos, "avisos": avisos}

    def _gasto_anular(self, uid: int, chave: str, t: int) -> dict:
        """Põe de volta o que uma baixa tirou.

        Só devolve à bobine que ainda estiver **exactamente** como a baixa a
        deixou. Se entretanto a bobine foi pesada à mão, ou gastou-se mais dela,
        repor o valor antigo era apagar essa correcção -- nesse caso deixa-se
        quieta e diz-se qual foi."""
        g = linha("SELECT * FROM gastos WHERE user_id=? AND chave=?", (uid, chave))
        if not g:
            return {"erro": "essa baixa não existe"}
        if g["estado"] != "aplicado":
            return {"erro": "essa baixa já tinha sido anulada"}
        d = json.loads(g["detalhe"] or "{}")
        repostas, mexidas = [], []
        for c in d.get("consumos", []):
            b = linha("SELECT * FROM bobines WHERE id=? AND user_id=?", (c["bobine_id"], uid))
            if not b:
                continue
            if abs(float(b["restante_g"] or 0) - float(c["depois"])) > 0.5:
                mexidas.append(c["bobine_id"])
                continue
            executa("UPDATE bobines SET restante_g=?, estado=?, aberto_em=?,"
                    " actualizado_em=? WHERE id=? AND user_id=?",
                    (c["antes"], c["estado_antes"] or "selado", c.get("aberto_em_antes", ""),
                     t, c["bobine_id"], uid))
            repostas.append(c["bobine_id"])
        executa("UPDATE gastos SET estado='anulado', anulado_em=? WHERE id=?", (t, g["id"]))
        return {"ok": True, "repostas": repostas, "mexidas": mexidas}

    def _cookie(self, token: str) -> dict:
        return {"Set-Cookie":
                f"{SESSION_COOKIE}={token}; Path=/; Max-Age={SESSION_DIAS * 86400};"
                " HttpOnly; SameSite=Lax"}


def main() -> None:
    ap = argparse.ArgumentParser(description="Bobina — logística de filamento 3D")
    ap.add_argument("--host", default="0.0.0.0")
    ap.add_argument("--port", type=int, default=8100)
    ap.add_argument("--data-dir", default=str(Path.home() / ".local/share/bobina"))
    args = ap.parse_args()

    abre_db(Path(args.data_dir))
    token_ponte()
    mimetypes.add_type("application/manifest+json", ".webmanifest")
    threading.Thread(target=ciclo_tracker, daemon=True).start()

    srv = ThreadingHTTPServer((args.host, args.port), Handler)
    srv.daemon_threads = True
    print(f"Bobina {VERSAO} em http://{args.host}:{args.port}  (dados: {args.data_dir})",
          flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        _tracker_stop.set()
        srv.server_close()


if __name__ == "__main__":
    main()
