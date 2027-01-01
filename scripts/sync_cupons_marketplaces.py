#!/usr/bin/env python3
"""SOL GARIMPA - catálogo informativo de cupons de sete lojas.

Fontes: Pelando, Cuponomia, Meliuz e Workers proprios ja existentes.
Extrai apenas dados factuais publicamente anunciados; nao contorna bloqueios,
nao copia links de afiliados alheios, nao afirma que foi testado no checkout.
"""
import concurrent.futures
import datetime as dt
import json
import re
import sys
import subprocess
import unicodedata
from pathlib import Path
from urllib.parse import urlsplit, parse_qs

import requests
from bs4 import BeautifulSoup

UTC = dt.timezone.utc
NOW = dt.datetime.now(UTC)
STAMP = NOW.isoformat(timespec="seconds")
ROOT = Path(__file__).resolve().parents[1]
OUTPUT = ROOT / "docs" / "central"
BASE_WORKER = "https://sol-garimpa-cupons.contato-solgarimpa.workers.dev/?loja="
SHEIN_WORKER = "https://sol-garimpa-shein-cupons.contato-solgarimpa.workers.dev/?loja=Shein"
HEADERS = {
    "User-Agent": "SolGarimpaCouponMonitor/1.1 (+https://www.ofertaspravc.com.br)",
    "Accept": "text/html,application/json;q=0.9,*/*;q=0.8",
    "Accept-Language": "pt-BR,pt;q=0.9",
}
MARKETS = {
    "mercado-livre": {
        "name": "Mercado Livre", "worker": "Mercado Livre",
        "pelando": "mercado-livre", "cuponomia": "mercado-livre",
        "meliuz": "cupom-desconto-mercado-livre",
    },
    "shopee": {
        "name": "Shopee", "worker": "Shopee",
        "pelando": "shopee", "cuponomia": "shopee", "meliuz": "cupom-shopee",
    },
    "magalu": {
        "name": "Magalu", "worker": "Magalu",
        "pelando": "magalu", "cuponomia": "magalu",
        "meliuz": "cupom-magazine-luiza",
    },
    "aliexpress": {
        "name": "AliExpress", "worker": "AliExpress",
        "pelando": "aliexpress", "cuponomia": "aliexpress",
        "meliuz": "cupom-aliexpress",
    },
    "shein": {
        "name": "SHEIN", "worker": "Shein",
        "pelando": "shein", "cuponomia": "shein", "meliuz": "cupom-shein",
    },
    "amazon": {
        "name": "Amazon", "worker": "Amazon",
        "pelando": "amazon", "cuponomia": "amazon",
        "meliuz": "cupom-desconto-amazon",
    },
    "ifood": {
        "name": "iFood", "worker": "iFood",
        "pelando": "ifood", "cuponomia": "ifood",
        "meliuz": "cupom-ifood",
    },
}
# Alguns agregadores exibem instrucoes ("OFERTANOLINK") no lugar de vouchers.
# Nao tratar esses textos como codigos copiaveis.
INVALID_CODES = frozenset({
    "CUPOM", "CUPOMAQUI", "CUPOMNOLINK", "GANHECUPOM",
    "GARANTADESCONTO", "GANHEDESCONTO", "RESGATECUPONS",
    "DESCONTONOLINK", "DESCONTOAQUI", "OFERTANOLINK", "COPIAR",
    "SHOPEE", "VERCUPOM", "PEGARCUPOM", "PEGUECUPOM",
    # Rotulos de acionamento extraidos de agregadores nao sao vouchers.
    "CUPOMAUTOMATICO", "PROMONOLINK", "PEGUEAQUI", "CONFIRANOLINK",
    "GANHEAQUI", "ATIVEAPROMO", "APROVEITEAQUI", "DESCONTOJAATIVO",
    "CLIQUEEGANHE", "RESGATEAQUI", "ALIEXPRESS",
    "ACESSEEGANHE", "ATIVENOLINK", "MAGAZINE", "MAGALU", "AMAZON",
    "SHEIN", "IFOOD", "MERCADOLIVRE", "MERCADO",
})

EXCLUDE = re.compile(
    r"perguntas frequentes|principais duvidas|todos os cupons|confira todos|"
    r"como (usar|conseguir|funciona|ganhar)|por que meu|resumo de|"
    r"onde encontrar|a loja e confiavel|avalie |pessoas que|"
    r"cadastre-se|instale a extensao|teste descontos|"
    r"descubra os melhores|regras e excecoes|"
    r"o cupom expira|tem como acumular|"
    r"compra segura|programa de afiliados|cupom .{1,35} que funciona|economize com o cupom|"
    r"voce ainda pode ganhar cashback",
    re.I,
)
EXCLUSIVE = re.compile(
    r"exclusivo (?:para quem vem|no site|na plataforma|do|da|de|pelo|pela) "
    r"(?:meliuz|cuponomia|pelando)|"
    r"exclusivo meliuz|cashback exclusivo (?:da|do) (?:meliuz|cuponomia)",
    re.I,
)

# Nao publicar codigos que a propria fonte identifica como indisponiveis.
INACTIVE_TITLE = re.compile(
    r"^\s*(?:\[\s*(?:resgatad[oa]|esgotad[oa]|expirad[oa]|vencid[oa]|encerrad[oa]|finalizad[oa])\s*\]"
    r"|(?:cupom\s+)?(?:esgotad[oa]|expirad[oa]|vencid[oa]|encerrad[oa]|finalizad[oa])\b)",
    re.I,
)


def plain(value):
    return re.sub(r"\s+", " ", BeautifulSoup(str(value or ""), "html.parser").get_text(" ", strip=True)).strip()


def norm(value):
    return "".join(c for c in unicodedata.normalize("NFKD", str(value or "")) if not unicodedata.combining(c)).casefold()


def percentage_or_amount(title):
    title = plain(title)
    m = re.search(r"(\d+(?:[.,]\d+)?)\s*%", title)
    if m:
        return m.group(1) + "% OFF"
    m = re.search(r"R\$\s*(\d+(?:[.,]\d{1,2})?)", title)
    if m and re.search(r"off|cupom|desconto|economiz|ganh|garant|abatimento", norm(title)):
        return "R$ " + m.group(1) + " OFF"
    if re.search(r"frete gr[aá]tis", title, re.I):
        return "FRETE GRÁTIS"
    return "OFERTA"


def actual_code(block):
    # Nunca interpretar "CUPOMNOLINK" ou "GANHECUPOM" como codigo.
    for pat in (
        r"(?:Pegar|Ver|Usar)\s+cupom\s+([A-Z0-9][A-Z0-9_-]{3,34})(?![\w-])",
        r"(?<![\w-])([A-Z0-9][A-Z0-9_-]{3,34})\s+Copiar\b",
    ):
        for m in re.finditer(pat, block, re.I):
            cod = m.group(1).upper()
            if cod not in INVALID_CODES:
                return cod
    return ""


def summary(text):
    text = plain(text)[:350]
    text = re.sub(r"\+?\s*at[eé]?\s*\d+(?:[,.]\d+)?%\s*(?:de\s*)?cashback", "", text, flags=re.I)
    text = re.sub(r"cashback\s+(?:de\s+)?\d+(?:[,.]\d+)?%", "", text, flags=re.I)
    return text.strip(" ;.-")[:190]


def as_time(val):
    if not val:
        return None
    try:
        d = dt.datetime.fromisoformat(str(val).replace("Z", "+00:00"))
        return (d if d.tzinfo else d.replace(tzinfo=UTC)).astimezone(UTC)
    except (ValueError, TypeError):
        return None


BRAZIL_TZ = dt.timezone(dt.timedelta(hours=-3))

def textual_expiry(title, desc, published=None):
    """Recognize explicit local-date validity, not arbitrary numbers in voucher codes."""
    text = norm(title + " " + desc)
    match = re.search(
        r"(?:valid[oa]\s+(?:somente\s+|apenas\s+)?(?:ate|em|no dia)|"
        r"expira\s+(?:em|dia)|validade\s*[:\-]?)\s*"
        r"(\d{1,2})[/.](\d{1,2})(?:[/.](\d{4}|\d{2}))?\b(?![/.]\d)", text
    )
    if match:
        day, month = int(match[1]), int(match[2])
        stamp = (as_time(published) or NOW).astimezone(BRAZIL_TZ)
        if match[3]:
            year = int(match[3]) + (2000 if len(match[3]) == 2 else 0)
        else:
            year = stamp.year
            if stamp.month == 1 and month == 12:
                year -= 1
            elif stamp.month == 12 and month == 1:
                year += 1
        try:
            return dt.datetime(year, month, day, tzinfo=BRAZIL_TZ).astimezone(UTC) + dt.timedelta(days=1)
        except ValueError:
            return None
    return None


def past_single_day_campaign(title, published=None):
    """Hide dated shopping-event labels after their day unless explicit validity is supplied."""
    match = re.search(r"\b(0?[1-9]|1[0-2])\.(0?[1-9]|1[0-2])\b", norm(title))
    if not match or int(match[1]) != int(match[2]):
        return False
    local = NOW.astimezone(BRAZIL_TZ).date()
    observed = as_time(published)
    year = observed.astimezone(BRAZIL_TZ).year if observed else local.year
    return dt.date(year, int(match[2]), int(match[1])) < local


def record(title, code, desc, source, url, published=None, expiry=None):
    raw_title, raw_desc = plain(title), plain(desc)
    title = raw_title[:175]
    desc = summary(raw_desc)
    normalized = norm(title)
    if len(title) < 10 or "?" in title or EXCLUDE.search(normalized) or INACTIVE_TITLE.search(title):
        return None
    if EXCLUSIVE.search(norm(title + " " + desc)):
        return None
    if not re.search(
        r"cupom|off|desconto|oferta|frete gratis|voucher|economiz|ganh|garant|"
        r"promoc|reais|r\$|%|relampago|codigo|sele[cç]|eletro",
        normalized,
    ):
        return None
    expires = as_time(expiry)
    if expiry and not expires:
        return None
    declared = textual_expiry(raw_title, raw_desc, published)
    if declared and (not expires or declared < expires):
        expires = declared
    if not expires and past_single_day_campaign(raw_title, published):
        return None
    if not expires:
        local = NOW.astimezone(BRAZIL_TZ)
        # "Hoje" sem data de origem não pode ser renovado a cada consulta.
        if re.search(r"\bhoje\b", normalized):
            origin = as_time(published)
            if not origin:
                return None
            expires = origin.astimezone(BRAZIL_TZ).replace(
                hour=0, minute=0, second=0, microsecond=0
            ).astimezone(UTC) + dt.timedelta(days=1)
        elif re.search(r"\b(?:de natal|no natal|natal amazon)\b", normalized) and not re.search(r"\bpos[- ]natal\b", normalized):
            if local.month < 10:
                return None
            expires = dt.datetime(local.year, 12, 26, tzinfo=BRAZIL_TZ).astimezone(UTC)
    if published and as_time(published) and as_time(published) > NOW + dt.timedelta(minutes=5):
        return None
    if expires and expires <= NOW:
        return None
    code = plain(code).replace(" ", "").upper()[:50]
    if code in INVALID_CODES or (code and not re.fullmatch(r"[A-Z0-9_-]{4,50}", code)):
        code = ""
    # Descontos resgatados no produto, sem digitacao, nunca sao codigos copiaveis.
    if re.search(r"n[aã]o [eé] necess[aá]rio (?:inserir|digitar) (?:o )?c[oó]digo|desconto j[aá] aplicado", norm(title + " " + desc)):
        code = ""
    return {
        "title": title,
        "couponCode": code,
        "discountText": percentage_or_amount(title),
        "description": desc or "Confira os produtos participantes e as condições na loja.",
        "sources": [source],
        "sourceUrl": url,
        "publishedAt": published if as_time(published) else None,
        "expiresAt": expires.isoformat() if expires else None,
        "observedAt": STAMP,
        "status": "listed",
    }


def get(url, json_mode=False):
    r = requests.get(url, headers=HEADERS, timeout=18)
    r.raise_for_status()
    if json_mode:
        return r.json()
    if "html" not in r.headers.get("Content-Type", "text/html").lower():
        raise RuntimeError("resposta nao HTML")
    if len(r.text) < 700 or any(s in r.text.lower() for s in ("access denied", "just a moment", "captcha required")):
        raise RuntimeError("site bloqueou ou nao retornou conteudo")
    return BeautifulSoup(r.text, "html.parser")


def source_url(conf, source):
    if source == "Pelando":
        return "https://www.pelando.com.br/cupons-de-descontos/" + conf["pelando"]
    if source == "Cuponomia":
        return "https://www.cuponomia.com.br/desconto/" + conf["cuponomia"]
    if source == "Seletronic":
        return "https://ofertas.seletronic.com.br/loja/ifood/cupons/"
    return "https://www.meliuz.com.br/desconto/" + conf["meliuz"]


def block_of_heading(h):
    # Nunca ligar o codigo do cartao vizinho a este titulo.
    best = h
    for cur in list(h.parents)[:6]:
        if len(cur.find_all(["h2", "h3"], limit=2)) > 1:
            break
        txt = cur.get_text(" ", strip=True)
        if len(txt) > 1600:
            break
        best = cur
        if actual_code(txt):
            break
    return best


def parse_site(conf, source):
    url = source_url(conf, source)
    doc = get(url)
    out = []
    if source == "Cuponomia":
        for li in doc.select("li"):
            h = li.find("h3")
            if not h:
                continue
            title = h.get_text(" ", strip=True)
            all_text = li.get_text(" ", strip=True)
            if len(all_text) > 3500:
                continue
            p = [x.get_text(" ", strip=True) for x in li.find_all("p")]
            desc = next((x for x in p if 25 <= len(x) <= 250 and re.search(r"pedido|compra|desconto|valido|sele|carrinho|regulamento|oferta", norm(x))), "")
            r = record(title, actual_code(all_text), desc, source, url)
            if r:
                out.append(r)
    else:
        expired_section = False
        for h in doc.find_all(["h2", "h3"]):
            title = h.get_text(" ", strip=True)
            n = norm(title)
            if re.search(r"cupons (?:expirados|vencidos)", n):
                expired_section = True
                continue
            if expired_section:
                continue
            if source == "Pelando" and not re.search(r"cupom|r\$|off|%|frete|desconto|voucher", n):
                continue
            block = block_of_heading(h)
            full_text = block.get_text(" ", strip=True)
            if re.search(r"\b(?:expirad[oa]|esgotad[oa]|vencid[oa]|encerrad[oa]|finalizad[oa])\b", norm(full_text[:120])):
                continue
            ps = [p.get_text(" ", strip=True) for p in block.find_all("p")]
            desc = next((p for p in ps if 24 <= len(p) <= 250 and p != title and not re.search(r"cashback", norm(p))), "")
            r = record(title, actual_code(full_text), desc, source, url)
            if r:
                out.append(r)
    if not out or (len(out) == 1 and not out[0]["couponCode"]):
        raise ValueError("amostra insuficiente ou pagina bloqueada")
    return out


def parse_seletronic_ifood(conf):
    """Lê somente vouchers públicos; nunca usa o redirecionamento afiliado da fonte."""
    url = source_url(conf, "Seletronic")
    doc = get(url)
    out = []
    for h in doc.find_all("h3"):
        title = h.get_text(" ", strip=True)
        if not re.search(r"cupom|desconto|off", norm(title)):
            continue
        code = ""
        current = h
        for _ in range(9):
            current = current.parent
            if current is None:
                break
            txt = current.get_text(" ", strip=True)
            if len(txt) > 2400 or len(current.find_all("h3")) > 2:
                break
            match = re.search(r"\b([A-Z][A-Z0-9_-]{3,34})\s*\(?\s*Copiar\b", txt, re.I)
            if match:
                code = match.group(1).upper()
                break
            for link in current.find_all("a"):
                label = link.get_text(" ", strip=True)
                if "copiar" not in norm(label):
                    continue
                match = re.match(r"\s*([A-Z][A-Z0-9_-]{3,34})\b", label, re.I)
                if match:
                    code = match.group(1).upper()
                    break
            if code:
                break
        if not code or code in INVALID_CODES:
            continue
        row = record(title, code, "Confira a elegibilidade do código diretamente no iFood.", "Seletronic", url)
        if row:
            out.append(row)
    if not out:
        raise ValueError("Seletronic não expôs cupons legíveis")
    return out


def deep_coupons(value, depth=0):
    if depth > 7:
        return []
    if isinstance(value, list):
        return [r for item in value[:1200] for r in deep_coupons(item, depth + 1)]
    if not isinstance(value, dict):
        return []
    if isinstance(value.get("title"), str) and (
        "couponCode" in value or "solGarimpaSource" in value
        or "code" in value or "discountPercentage" in value
    ):
        return [value]
    return [
        r for key in ("data", "stores", "coupons", "cupons", "items", "result", "results", "offers", "vouchers")
        if key in value for r in deep_coupons(value[key], depth + 1)
    ]


def parse_worker(market, conf):
    url = (SHEIN_WORKER if market == "shein" else BASE_WORKER + requests.utils.quote(conf["worker"]))
    obj = get(url, json_mode=True)
    out = []
    for c in deep_coupons(obj):
        if market == "shein" and norm(c.get("status")) == "unverified":
            # Nunca renovar a data de um registro historico sem data de origem.
            published = c.get("createdAt") or c.get("publishedAt")
            dt_published = as_time(published)
            if not dt_published or not (dt.timedelta(minutes=-5) <= NOW - dt_published <= dt.timedelta(hours=24)):
                continue
            row = record(
                c.get("title"), c.get("couponCode"),
                c.get("description") or c.get("rulesDescription"),
                plain(c.get("solGarimpaSource")) or "Worker SHEIN",
                url, published,
                c.get("expiresAt") or c.get("expirationDate") or c.get("validUntil") or c.get("endDate")
            )
            if row:
                row["status"] = "unverified"
                out.append(row)
            continue
        if norm(c.get("status", "active")) not in ("active", "ativo", "listed"):
            continue
        source_text = norm(c.get("solGarimpaSource", ""))
        src = "Pelando" if "pelando" in source_text else (
            "Meliuz" if "meliuz" in source_text else "Worker existente"
        )
        published = c.get("createdAt") or c.get("publishedAt")
        dt_published = as_time(published)
        # O Worker historico continha codigos sem data ou publicados ha semanas.
        # So importar como complemento cupons do Pelando com data recente.
        # Itens Meliuz so entram se aparecerem na pagina publica atual.
        if src != "Pelando" or not dt_published:
            continue
        if NOW < dt_published - dt.timedelta(minutes=5) or NOW - dt_published > dt.timedelta(hours=24):
            continue
        r = record(
            c.get("title"), c.get("couponCode") or c.get("code"),
            c.get("description") or c.get("rulesDescription"),
            src, url, published,
            c.get("expiresAt") or c.get("expirationDate") or c.get("validUntil") or c.get("endDate")
        )
        if r:
            out.append(r)
    if not out:
        raise ValueError("Worker sem cupons no formato esperado")
    return out



def amazon_official_url(value):
    """Aceita somente HTTPS no dominio brasileiro oficial da Amazon."""
    value = plain(value)
    try:
        part = urlsplit(value)
        if part.scheme != "https" or part.hostname not in ("amazon.com.br", "www.amazon.com.br"):
            return ""
        if part.username or part.password or not part.path or part.path == "/":
            return ""
        return value
    except ValueError:
        return ""


def amazon_affiliate_url(value):
    """Aceita link HTTPS longo para pagina Amazon com a ID oficial Sol Garimpa."""
    url = amazon_official_url(value)
    if not url:
        return ""
    params = parse_qs(urlsplit(url).query)
    return url if params.get("tag") == ["solgarimpaofe-20"] else ""


def parse_amazon_manual():
    """Ofertas com links de associado, registradas manualmente; sem teste no carrinho."""
    arquivo = ROOT / "docs" / "central" / "amazon-ofertas-oficiais.json"
    if not arquivo.exists():
        return []
    dados = json.loads(arquivo.read_text(encoding="utf-8"))
    saida = []
    for bruto in dados.get("offers", []):
        if not isinstance(bruto, dict):
            continue
        url = amazon_affiliate_url(bruto.get("affiliateUrl"))
        conferido = as_time(bruto.get("checkedAt"))
        if not url or not conferido or not (dt.timedelta(0) <= NOW - conferido <= dt.timedelta(hours=48)):
            continue
        oferta = record(
            bruto.get("title"), bruto.get("couponCode"),
            bruto.get("description"), "Amazon oficial (cadastro manual)",
            url, bruto.get("checkedAt"), bruto.get("expiresAt"),
        )
        if oferta:
            oferta["affiliateUrl"] = url
            oferta["status"] = "unverified"
            saida.append(oferta)
    return saida


def combine(items):
    merged = {}
    for c in items:
        key_code = norm(c["couponCode"])
        key_title = re.sub(r"[^a-z0-9]+", "", norm(c["title"]))
        # Deduplicacao por codigo, ou por titulo quando nao tem codigo.
        key = ("code:" + key_code) if key_code else ("title:" + key_title)
        old = merged.get(key)
        if not old:
            merged[key] = c
            continue
        if c.get("expiresAt") and (not old.get("expiresAt") or as_time(c["expiresAt"]) < as_time(old["expiresAt"])):
            old["expiresAt"] = c["expiresAt"]
        for s in c["sources"]:
            if s not in old["sources"]:
                old["sources"].append(s)
        if len(c.get("description", "")) > len(old.get("description", "")) and len(c["description"]) < 180:
            old["description"] = c["description"]
        if as_time(c.get("publishedAt")) and (not as_time(old.get("publishedAt")) or
                                               as_time(c["publishedAt"]) > as_time(old["publishedAt"])):
            old["publishedAt"] = c["publishedAt"]
        # Complemento manual so fornece URL da propria Amazon, nao redirecionamento de agregador.
        if c.get("affiliateUrl") and not old.get("affiliateUrl"):
            old["affiliateUrl"] = c["affiliateUrl"]
    values = list(merged.values())
    values.sort(key=lambda c: (
        -int(c["status"] == "listed"),
        -int(bool(c["couponCode"])),
        -(as_time(c.get("publishedAt")) or dt.datetime(1970,1,1,tzinfo=UTC)).timestamp(),
        -len(c["sources"]),
        norm(c["title"]),
    ))
    return values[:250]


def prior_catalogs(path):
    if not path.is_file():
        return
    try:
        latest = json.loads(path.read_text(encoding="utf-8"))
        yield latest
        if "couponHistory" in latest or path.parent != ROOT / "docs" / "central":
            return
        # Inicializa o histórico uma só vez, a partir dos catálogos reais.
        rel = path.relative_to(ROOT).as_posix()
        def git(*args):
            return subprocess.check_output(["git", *args], cwd=ROOT, text=True,
                                           stderr=subprocess.DEVNULL, timeout=10)
        for sha in git("log", "--since=48 hours ago", "-80", "--format=%H", "--", rel).splitlines():
            yield json.loads(git("show", sha + ":" + rel))
    except (OSError, ValueError, subprocess.SubprocessError):
        return


def apply_history(rows, catalogs):
    history = {}
    for catalog in catalogs:
        history.update(catalog.get("couponHistory", {}))
        for old in catalog.get("coupons", []):
            key = old.get("couponCode")
            if not key:
                continue
            entry = history.setdefault(key, {})
            for field, value in (("firstSeenAt", old.get("firstSeenAt") or old.get("observedAt")),
                                 ("publishedAt", old.get("publishedAt")), ("expiresAt", old.get("expiresAt"))):
                value = as_time(value)
                prev = as_time(entry.get(field))
                if value and (not prev or (value < prev if field == "firstSeenAt" else value > prev)):
                    entry[field] = value.isoformat()
    keep = []
    local = NOW.astimezone(BRAZIL_TZ)
    for row in rows:
        code = row["couponCode"]
        if not code:
            keep.append(row)
            continue
        entry = history.setdefault(code, {})
        published = as_time(row.get("publishedAt"))
        if published and published > (as_time(entry.get("publishedAt")) or dt.datetime.min.replace(tzinfo=UTC)):
            if as_time(entry.get("expiresAt")) and published >= as_time(entry["expiresAt"]):
                entry.pop("expiresAt", None)
            entry["publishedAt"] = published.isoformat()
        if row.get("expiresAt"):
            entry["expiresAt"] = row["expiresAt"]
        entry.setdefault("firstSeenAt", STAMP)
        entry["lastSeenAt"] = STAMP
        row.update({k: entry[k] for k in ("firstSeenAt", "publishedAt", "expiresAt") if k in entry})
        end = as_time(row.get("expiresAt"))
        if end and end <= NOW:
            continue
        if not end:
            origin = as_time(row.get("publishedAt"))
            if origin and NOW - origin >= dt.timedelta(hours=24):
                continue
            if ("NATAL" in code or "N4T4L" in code) and "POSNATAL" not in code and not (local.month == 12 and local.day <= 25):
                continue
            if re.match(r"^(?:BLACK(?:AE|AFF)?[0-9]+|AFFBF[0-9]+)$", code) and local.month != 11:
                continue
            first = as_time(entry["firstSeenAt"])
            if not origin and first and past_single_day_campaign(row["title"], entry["firstSeenAt"]):
                continue
            if not origin and first and first.astimezone(BRAZIL_TZ).year < local.year and (
                code.startswith(("DEZESPORTE", "F1N4LD04N0", "BOASFESTAS")) or
                re.search(r"\b(?:fim de ano|final de ano|dezembro)\b", norm(row["title"]))
            ):
                continue
            if "HOJE" in code and (origin or as_time(entry["firstSeenAt"])).astimezone(BRAZIL_TZ).date() != local.date():
                continue
        keep.append(row)
    return keep, {k:v for k,v in history.items()
                  if (as_time(v.get("lastSeenAt")) or dt.datetime.min.replace(tzinfo=UTC)) >= NOW - dt.timedelta(days=7)}


def process(market, conf):
    all_items, statuses = [], {}
    tasks = [(name, source_url(conf, name)) for name in ("Pelando", "Cuponomia", "Meliuz")]
    with concurrent.futures.ThreadPoolExecutor(max_workers=5) as pool:
        futures = {pool.submit(parse_site, conf, name): name for name, _ in tasks}
        if market == "ifood":
            futures[pool.submit(parse_seletronic_ifood, conf)] = "Seletronic"
        futures[pool.submit(parse_worker, market, conf)] = "WorkerExistente"
        for future in concurrent.futures.as_completed(futures):
            name = futures[future]
            try:
                items = future.result()
                all_items.extend(items)
                statuses[name] = {"ok": True, "quantidade": len(items)}
            except Exception as e:
                statuses[name] = {"ok": False, "quantidade": 0, "erro": str(e)[:140]}
    if market == "amazon":
        try:
            oficiais = parse_amazon_manual()
            all_items.extend(oficiais)
            statuses["AmazonManual"] = {"ok": True, "quantidade": len(oficiais)}
        except (OSError, ValueError, TypeError, KeyError) as e:
            statuses["AmazonManual"] = {"ok": False, "quantidade": 0, "erro": str(e)[:140]}
    records = combine(all_items)
    # A interface nao divulga agregadores. Conservar sourceUrl no JSON como
    # metadado de auditoria; os HTMLs publicos nao exibem esse campo.
    nome_loja = conf["name"]
    if records:
        for item in records:
            item["sources"] = []
            if "pelando" in norm(item.get("description", "")):
                item["description"] = "Consulte as regras e a validade do cupom diretamente na loja."
            if "pelando" in norm(item.get("title", "")):
                item["title"] = f"Cupom {nome_loja} - confira as condicoes"
    # Diagnostico completo apenas nos logs; nomes dos agregadores nao vao para a pagina.
    print("STATUS FONTES", market, statuses, flush=True)
    statuses.pop("Pelando", None)
    if not records:
        print("ERRO", market, "sem dados; arquivo anterior preservado", statuses, flush=True)
        return False
    output = OUTPUT / (market + "-cupons.json")
    records, history = apply_history(records, prior_catalogs(output))
    current_source_health = {name: statuses[name] for name in sorted(statuses)}
    payload = {
        "market": market,
        "name": conf["name"],
        "generatedAt": STAMP,
        "refreshMinutes": 30,
        "count": len(records),
        "couponHistory": history,
        "sources": current_source_health,
        "note": "Cupons divulgados, nao validados no carrinho. Ofertas da Amazon com link especifico sao cadastradas manualmente ate autorizacao da API oficial.",
        "coupons": records,
    }
    output.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print("OK", market, len(records), "codigos", sum(bool(r["couponCode"]) for r in records), current_source_health, flush=True)
    return True


def main():
    OUTPUT.mkdir(parents=True, exist_ok=True)
    successes = sum(process(k, v) for k, v in MARKETS.items())
    print("Mercados gerados", successes, "/", len(MARKETS), flush=True)
    return 0 if successes > 0 else 1


if __name__ == "__main__":
    sys.exit(main())
