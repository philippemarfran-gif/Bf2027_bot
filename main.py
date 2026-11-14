import os
import re
import sys
import json
import time
import html
import logging
from datetime import datetime, timedelta, timezone
from concurrent.futures import ThreadPoolExecutor

import requests
import feedparser
from pydantic import BaseModel, Field
from google import genai
from google.genai import types

# ---------------------------------------------------------------------------
# Configuração
# ---------------------------------------------------------------------------
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger("radar")

# Aceita os nomes que você já usa e também os do outro bot
TELEGRAM_TOKEN = os.getenv("TELEGRAM_TOKEN") or os.getenv("TELEGRAM_BOT_TOKEN")
CHAT_ID = os.getenv("CHAT_ID") or os.getenv("TELEGRAM_CHAT_ID")
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY")

# --- SUAS PREFERÊNCIAS DE VIAGEM ---
ORIGENS_ACEITAS = ["RIO", "GIG", "SDU", "GRU", "CGH"]
TETO_NACIONAL = 600.0        # Valor máximo ida e volta para passagem nacional (R$)
TETO_INTERNACIONAL = 2800.0  # Valor máximo ida e volta para passagem internacional (R$)

# Tarefa simples de classificação: um modelo "flash" basta. Modelos "preview" costumam
# sair do ar sem aviso. Troque pela variável GEMINI_MODELS se o Google mudar os nomes.
MODELOS_GEMINI = os.getenv("GEMINI_MODELS", "gemini-3.8-flash,gemini-3.5-flash-lite").split(",")

MAX_POSTS_POR_FEED = 8        # posts mais recentes lidos de cada feed
MAX_IDADE_DIAS = 3            # promoções de viagem vencem rápido: ignora posts mais velhos
MAX_ANALISES = 30             # limite de chamadas ao Gemini por execução
PAUSA_ENTRE_CHAMADAS = 2.0    # segundos (evita erro 429)
HISTORICO_MAX = 500           # links lembrados (evita reanalisar)

ARQUIVO_HISTORICO = "enviados.json"
ARQUIVO_STATUS = "ultimo_status.json"

FEEDS = [
    "https://www.melhoresdestinos.com.br/feed",
    "https://www.passagensimperdiveis.com.br/feed/",
    "https://www.voenapromo.com.br/feed/",
    "https://www.melhorescartoes.com.br/feed",
    "https://www.melhoresviagens.com.br/feed/",
    "https://www.melhoresresorts.com.br/feed/",
    "https://www.viajenaviagem.com/feed/",
    "https://www.zarpo.com.br/mag/feed/",
    "https://www.passagensimperdiveis.com.br/categoria/hoteis/feed/",
]

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36"
    ),
    "Accept": "application/rss+xml, application/xml, text/xml, */*;q=0.8",
    "Accept-Language": "pt-BR,pt;q=0.9",
}

NOMES_ORIGEM = {
    "RIO": "Rio de Janeiro (qualquer aeroporto)", "GIG": "Rio de Janeiro/Galeão (GIG)",
    "SDU": "Rio de Janeiro/Santos Dumont (SDU)", "GRU": "São Paulo/Guarulhos (GRU)",
    "CGH": "São Paulo/Congonhas (CGH)",
}

try:
    from zoneinfo import ZoneInfo
    FUSO = ZoneInfo("America/Sao_Paulo")
except Exception:
    FUSO = timezone(timedelta(hours=-3))


class AnalisePromocao(BaseModel):
    vale_a_pena: bool = Field(description="True se for erro de tarifa ou promoção muito acima do normal.")
    tipo: str = Field(description="Um de: Passagem, Resort, Pacote.")
    internacional: bool = Field(description="True se o destino for internacional (só para Passagem/Pacote).")
    origem: str = Field(description="Um de: aceita, nao_aceita, nao_informada.")
    destino_ou_hotel: str = Field(description="Nome do destino ou do resort.")
    preco_texto: str = Field(description="Preço ou diária como aparece no post, ou 'Não informado'.")
    preco_numerico: float = Field(description="Preço em reais, só o número (0 se não informado ou fora de R$).")
    somente_ida: bool = Field(description="True se o preço informado é só da ida.")
    motivo: str = Field(description="Resumo em 1 frase curta do porquê a oferta vale a pena.")


# ---------------------------------------------------------------------------
# Arquivos de memória (precisam ser commitados no workflow para persistir)
# ---------------------------------------------------------------------------
def carregar_json(caminho, tipo_esperado):
    if os.path.exists(caminho):
        try:
            with open(caminho, "r", encoding="utf-8") as f:
                dados = json.load(f)
            if isinstance(dados, tipo_esperado):
                return dados
        except Exception:
            log.exception("Não consegui ler %s; começando do zero.", caminho)
    return tipo_esperado()


def salvar_json(caminho, dados):
    with open(caminho, "w", encoding="utf-8") as f:
        json.dump(dados, f, ensure_ascii=False, indent=2)


# ---------------------------------------------------------------------------
# Telegram (HTML com escape; confere a resposta)
# ---------------------------------------------------------------------------
def enviar_telegram(texto):
    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
    payload = {
        "chat_id": CHAT_ID,
        "text": texto[:4000],
        "parse_mode": "HTML",
        "disable_web_page_preview": False,
    }
    try:
        r = requests.post(url, json=payload, timeout=15)
        dados = r.json()
        if r.status_code == 200 and dados.get("ok"):
            log.info("Mensagem enviada ao Telegram.")
            return True
        log.error("Telegram recusou (status %s): %s", r.status_code, dados)
    except Exception:
        log.exception("Falha ao enviar para o Telegram.")
    return False


def agora():
    return datetime.now(FUSO)


def enviar_status_diario(stats):
    """Uma confirmação por dia (data no fuso de Brasília), com os números da varredura."""
    status = carregar_json(ARQUIVO_STATUS, dict)
    hoje = agora().strftime("%Y-%m-%d")
    if status.get("ultimo_envio") == hoje:
        return
    linhas = "\n".join(f"• {k}: {v}" for k, v in stats.items())
    msg = (
        "🟢 <b>STATUS DIÁRIO DO RADAR</b>\n\n"
        f"📅 {agora().strftime('%d/%m/%Y')}\n"
        "🤖 Bot ativo e monitorando os feeds.\n\n"
        f"<b>Última varredura:</b>\n{linhas}"
    )
    if enviar_telegram(msg):
        status["ultimo_envio"] = hoje
        salvar_json(ARQUIVO_STATUS, status)


# ---------------------------------------------------------------------------
# Leitura dos feeds
# ---------------------------------------------------------------------------
def limpar_html(texto, limite=1500):
    texto = re.sub(r"<[^>]+>", " ", str(texto or ""))
    return re.sub(r"\s+", " ", html.unescape(texto)).strip()[:limite]


def data_do_post(entry):
    parsed = entry.get("published_parsed") or entry.get("updated_parsed")
    if parsed:
        try:
            return datetime(*parsed[:6], tzinfo=timezone.utc)
        except Exception:
            return None
    return None


def ler_feed(url):
    """Baixa o feed com User-Agent e timeout (o feedparser sozinho costuma ser bloqueado)."""
    for tentativa in range(2):
        try:
            r = requests.get(url, headers=HEADERS, timeout=(5, 15))
            if r.status_code != 200:
                log.warning("[%s] status %s", url, r.status_code)
                return []
            feed = feedparser.parse(r.content)
            nome = (feed.feed.get("title") if getattr(feed, "feed", None) else None) or "Portal de Viagens"
            posts = []
            for e in feed.entries[:MAX_POSTS_POR_FEED]:
                link = e.get("link")
                titulo = e.get("title")
                if not link or not titulo:
                    continue
                posts.append({
                    "link": link,
                    "titulo": limpar_html(titulo, 300),
                    "resumo": limpar_html(e.get("summary") or titulo),
                    "fonte": nome,
                    "data": data_do_post(e),
                })
            if not posts:
                log.warning("[%s] nenhum post lido (não parece um feed RSS válido).", url)
            else:
                log.info("[%s] %d posts lidos.", nome, len(posts))
            return posts
        except Exception as e:
            log.warning("[%s] tentativa %d falhou: %s", url, tentativa + 1, e)
            time.sleep(1)
    return []


# ---------------------------------------------------------------------------
# Gemini (com descoberta automática de modelo)
# ---------------------------------------------------------------------------
_modelos_ativos = [m.strip() for m in MODELOS_GEMINI if m.strip()]
_descoberta_feita = False


def descobrir_modelos(client):
    try:
        nomes = []
        for m in client.models.list():
            nome = (getattr(m, "name", "") or "").replace("models/", "")
            acoes = getattr(m, "supported_actions", None) or []
            if ("flash" in nome and "generateContent" in acoes
                    and not any(x in nome for x in ("image", "tts", "live", "audio"))):
                nomes.append(nome)
        nomes.sort(reverse=True)
        log.info("Modelos Gemini 'flash' disponíveis: %s", nomes[:8])
        return nomes[:4]
    except Exception:
        log.exception("Não consegui listar os modelos do Gemini.")
        return []


def montar_prompt(post):
    origens = "; ".join(NOMES_ORIGEM.get(o, o) for o in ORIGENS_ACEITAS)
    data = post["data"].astimezone(FUSO).strftime("%d/%m/%Y") if post["data"] else "não informada"
    return f"""
Você é um especialista em identificar 'Bug Fares' (erros de tarifa) e super promoções na Black Friday, cobrindo:
1. Passagens aéreas nacionais e internacionais.
2. Hospedagens em ótimos RESORTS nacionais (All-Inclusive, meia pensão ou hotéis de lazer de alto padrão).

Hoje é {agora().strftime('%d/%m/%Y')}. Analise esta postagem publicada pelo site '{post['fonte']}':
- Título: {post['titulo']}
- Data da publicação: {data}
- Resumo: {post['resumo']}

Filtros do Usuário:
- Origens de saída aceitas (voos/pacotes): {origens}
- Teto máximo para voo Nacional (ida e volta): R$ {TETO_NACIONAL:.0f}
- Teto máximo para voo Internacional (ida e volta): R$ {TETO_INTERNACIONAL:.0f}

Regras:
1. PASSAGENS: vale_a_pena=true se o preço for erro de tarifa ou muito abaixo da média de mercado.
2. RESORTS/PACOTES: vale_a_pena=true se for resort nacional de excelente qualidade com desconto agressivo,
   cortesia para crianças ou All-Inclusive imperdível (mesmo sem voo).
3. origem: 'aceita' se a saída incluir uma das origens aceitas; 'nao_aceita' se o post indicar APENAS
   outras origens; 'nao_informada' se o post não disser de onde sai (ou se for resort sem voo).
4. preco_numerico: só o número em reais. Se houver preço de ida e volta, use esse; se só houver ida,
   use-o e marque somente_ida=true. Se não houver preço em reais, use 0.
5. Não invente informações que não estejam no post.
""".strip()


def analisar_com_gemini(client, post):
    global _modelos_ativos, _descoberta_feita
    prompt = montar_prompt(post)
    config = types.GenerateContentConfig(
        response_mime_type="application/json",
        response_schema=AnalisePromocao,
        temperature=0.1,
    )
    for _ in range(2):
        for modelo in list(_modelos_ativos):
            try:
                res = client.models.generate_content(model=modelo, contents=prompt, config=config)
                if modelo != _modelos_ativos[0]:  # lembra o que funcionou
                    _modelos_ativos.remove(modelo)
                    _modelos_ativos.insert(0, modelo)
                return json.loads(res.text)
            except Exception as e:
                msg = str(e)
                log.warning("Gemini (%s) falhou: %s", modelo, msg[:200])
                if ("404" in msg or "NOT_FOUND" in msg) and modelo in _modelos_ativos:
                    _modelos_ativos.remove(modelo)
        if not _modelos_ativos and not _descoberta_feita:
            _descoberta_feita = True
            _modelos_ativos = descobrir_modelos(client)
            continue
        break
    return None


# ---------------------------------------------------------------------------
# Regras de negócio aplicadas no CÓDIGO (não só no prompt)
# ---------------------------------------------------------------------------
def decidir(analise):
    """Devolve (aprovado, motivo_da_rejeicao)."""
    if not analise.get("vale_a_pena"):
        return False, "IA: não vale a pena"
    if str(analise.get("origem", "")).lower() == "nao_aceita":
        return False, "origem fora da lista"

    tipo = str(analise.get("tipo", "")).lower()
    preco = analise.get("preco_numerico") or 0
    if tipo.startswith("passagem") and preco > 0:
        teto = TETO_INTERNACIONAL if analise.get("internacional") else TETO_NACIONAL
        if preco > teto:
            return False, f"R$ {preco:.0f} acima do teto de R$ {teto:.0f}"
    return True, ""


def montar_mensagem(post, analise):
    esc = html.escape
    tipo = str(analise.get("tipo", "Viagem"))
    emoji = "🏨" if tipo.lower().startswith("resort") else ("🧳" if tipo.lower().startswith("pacote") else "✈️")
    linhas = [
        "🚨 <b>SUPER PROMOÇÃO DETECTADA!</b> 🚨",
        f"📡 <b>Fonte:</b> {esc(post['fonte'])}",
        f"🏷️ <b>Categoria:</b> {esc(tipo)} {emoji}\n",
        f"📍 <b>Destino/Hotel:</b> {esc(str(analise.get('destino_ou_hotel', '')))}",
        f"💰 <b>Preço/Diária:</b> {esc(str(analise.get('preco_texto', 'Não informado')))}"
        + (" <i>(só ida)</i>" if analise.get("somente_ida") else ""),
    ]
    if str(analise.get("origem", "")).lower() == "nao_informada" and tipo.lower().startswith(("passagem", "pacote")):
        linhas.append("⚠️ <i>Origem não informada no post: confira no link.</i>")
    linhas += [
        f"💡 <b>Análise:</b> {esc(str(analise.get('motivo', '')))}\n",
        f'🔗 <a href="{esc(post["link"], quote=True)}">Ver a oferta</a>',
    ]
    return "\n".join(linhas)


# ---------------------------------------------------------------------------
# Execução principal
# ---------------------------------------------------------------------------
def checar_promocoes():
    faltando = [n for n, v in {
        "TELEGRAM_TOKEN": TELEGRAM_TOKEN, "CHAT_ID": CHAT_ID, "GEMINI_API_KEY": GEMINI_API_KEY,
    }.items() if not v]
    if faltando:
        log.error("Variáveis de ambiente ausentes: %s", ", ".join(faltando))
        sys.exit(1)

    client = genai.Client(api_key=GEMINI_API_KEY)
    historico = carregar_json(ARQUIVO_HISTORICO, list)
    vistos = set(historico)

    stats = {"posts_lidos": 0, "ja_vistos": 0, "antigos": 0, "duplicados": 0,
             "analisados": 0, "alertas": 0, "rejeitados": 0, "falhas_gemini": 0}

    try:
        with ThreadPoolExecutor(max_workers=4) as pool:
            listas = list(pool.map(ler_feed, FEEDS))
        posts = [p for lista in listas for p in lista]
        stats["posts_lidos"] = len(posts)

        limite_idade = datetime.now(timezone.utc) - timedelta(days=MAX_IDADE_DIAS)
        posts.sort(key=lambda p: p["data"] or datetime.min.replace(tzinfo=timezone.utc), reverse=True)

        titulos_vistos, falhas_seguidas, analises = set(), 0, 0
        for post in posts:
            if post["link"] in vistos:
                stats["ja_vistos"] += 1
                continue
            if post["data"] and post["data"] < limite_idade:
                stats["antigos"] += 1
                historico.append(post["link"]); vistos.add(post["link"])
                continue
            chave_titulo = re.sub(r"\W+", "", post["titulo"].lower())
            if chave_titulo in titulos_vistos:  # mesma promoção em vários sites
                stats["duplicados"] += 1
                historico.append(post["link"]); vistos.add(post["link"])
                continue
            if analises >= MAX_ANALISES:
                log.info("Limite de %d análises; o restante fica para a próxima rodada.", MAX_ANALISES)
                break

            analise = analisar_com_gemini(client, post)
            analises += 1
            stats["analisados"] += 1
            time.sleep(PAUSA_ENTRE_CHAMADAS)

            if analise is None:  # NÃO marca como visto: tenta de novo na próxima rodada
                stats["falhas_gemini"] += 1
                falhas_seguidas += 1
                if falhas_seguidas >= 3:
                    log.error("Gemini falhou 3 vezes seguidas; encerrando as análises desta rodada.")
                    break
                continue
            falhas_seguidas = 0
            titulos_vistos.add(chave_titulo)

            aprovado, motivo_rejeicao = decidir(analise)
            if aprovado:
                log.info("APROVADO: %s | %s", post["titulo"], analise.get("preco_texto"))
                if enviar_telegram(montar_mensagem(post, analise)):
                    stats["alertas"] += 1
                    historico.append(post["link"]); vistos.add(post["link"])
                # se o envio falhar, não marca como visto: tenta de novo depois
            else:
                stats["rejeitados"] += 1
                log.info("Rejeitado (%s): %s", motivo_rejeicao, post["titulo"])
                historico.append(post["link"]); vistos.add(post["link"])
    finally:
        salvar_json(ARQUIVO_HISTORICO, historico[-HISTORICO_MAX:])
        log.info("Resumo da execução: %s", stats)

    enviar_status_diario(stats)


if __name__ == "__main__":
    checar_promocoes()
