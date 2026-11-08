import os
import json
import requests
import feedparser
from datetime import datetime
from google import genai

# --- SUAS CREDENCIAIS DO GITHUB SECRETS ---
TELEGRAM_TOKEN = os.environ.get("TELEGRAM_TOKEN")
CHAT_ID = os.environ.get("CHAT_ID")
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY")

# --- SUAS PREFERÊNCIAS DE VIAGEM ---
ORIGENS_ACEITAS = ["RIO", "GIG", "SDU", "GRU", "CGH"]
TETO_NACIONAL = 600.0        # Valor máximo ida e volta para passagem nacional (R$)
TETO_INTERNACIONAL = 2800.0  # Valor máximo ida e volta para passagem internacional (R$)

client = genai.Client(api_key=GEMINI_API_KEY)

# --- LISTA COMPLETA DE FONTES (PASSAGENS + RESORTS & PACOTES) ---
FEEDS = [
    "https://www.melhoresdestinos.com.br/feed",
    "https://www.passagensimperdiveis.com.br/feed/",
    "https://www.voenapromo.com.br/feed/",
    "https://www.melhorescartoes.com.br/feed",
    "https://www.melhoresviagens.com.br/feed/",
    "https://www.melhoresresorts.com.br/feed/",
    "https://www.viajenaviagem.com/feed/",
    "https://www.zarpo.com.br/mag/feed/",
    "https://www.passagensimperdiveis.com.br/categoria/hoteis/feed/"
]

ARQUIVO_HISTORICO = "enviados.json"
ARQUIVO_STATUS = "ultimo_status.json"

def carregar_historico():
    """Carrega o histórico garantindo que sempre retorna uma lista."""
    if os.path.exists(ARQUIVO_HISTORICO):
        try:
            with open(ARQUIVO_HISTORICO, "r", encoding="utf-8") as f:
                dados = json.load(f)
                if isinstance(dados, list):
                    return dados
        except Exception:
            return []
    return []

def carregar_status():
    """Carrega o status diário garantindo que sempre retorna um dicionário."""
    if os.path.exists(ARQUIVO_STATUS):
        try:
            with open(ARQUIVO_STATUS, "r", encoding="utf-8") as f:
                dados = json.load(f)
                if isinstance(dados, dict):
                    return dados
        except Exception:
            return {}
    return {}

def salvar_json(caminho, dados):
    with open(caminho, "w", encoding="utf-8") as f:
        json.dump(dados, f, ensure_ascii=False, indent=2)

def enviar_telegram(texto):
    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
    payload = {
        "chat_id": CHAT_ID,
        "text": texto,
        "parse_mode": "Markdown",
        "disable_web_page_preview": False
    }
    try:
        requests.post(url, data=payload, timeout=10)
    except Exception as e:
        print(f"Erro ao enviar no Telegram: {e}")

def verificar_e_enviar_status_diario():
    """Envia uma mensagem de confirmação de funcionamento apenas 1 vez por dia."""
    status = carregar_status()
    hoje = datetime.now().strftime("%Y-%m-%d")
    
    if status.get("ultimo_envio") != hoje:
        mensagem_status = (
            f"🟢 **STATUS DIÁRIO DO RADAR**\n\n"
            f"📅 Data: {datetime.now().strftime('%d/%m/%Y')}\n"
            f"🤖 O seu bot está ativo, monitorando os feeds e pronto para a Black Friday!"
        )
        enviar_telegram(mensagem_status)
        status["ultimo_envio"] = hoje
        salvar_json(ARQUIVO_STATUS, status)

def analisar_com_gemini(titulo, resumo, nome_fonte):
    prompt = f"""
    Você é um especialista em identificar 'Bug Fares' (erros de tarifa) e super promoções na Black Friday, cobrindo:
    1. Passagens aéreas nacionais e internacionais.
    2. Hospedagens em ótimos RESORTS nacionais (All-Inclusive, meia pensão ou hotéis de lazer de alto padrão).
    
    Analise esta postagem publicada pelo site '{nome_fonte}':
    - Título: {titulo}
    - Resumo: {resumo}
    
    Filtros do Usuário:
    - Origens de saída aceitas (para voos/pacotes): {ORIGENS_ACEITAS}
    - Teto máx para voo Nacional: R$ {TETO_NACIONAL}
    - Teto máx para voo Internacional: R$ {TETO_INTERNACIONAL}
    
    Regras de Avaliação:
    1. Para PASSAGENS: 'vale_a_pena' = true se o preço for um erro de tarifa ou muito abaixo da média de mercado saindo das origens aceitas.
    2. Para RESORTS/PACOTES: 'vale_a_pena' = true se for uma oferta em resort nacional de excelente qualidade com desconto agressivo, cortesia para crianças ou tarifa All-Inclusive imperdível (mesmo que não exija voo).
    
    Responda EXATAMENTE em formato JSON com a seguinte estrutura:
    {{
        "vale_a_pena": true ou false,
        "origem_valida": true ou false,
        "tipo": "Passagem", "Resort" ou "Pacote",
        "destino_ou_hotel": "Nome do Destino ou do Resort",
        "preco": "Preço/Diária encontrada ou 'Não informado'",
        "motivo": "Resumo em 1 frase curta do porquê a oferta é imperdível"
    }}
    """
    try:
        response = client.models.generate_content(
            model="gemini-3.1-pro-preview",
            contents=prompt,
            config={"response_mime_type": "application/json"}
        )
        return json.loads(response.text)
    except Exception as e:
        print(f"Erro na análise do Gemini: {e}")
        return None

def checar_promocoes():
    # 1. Envia a confirmação diária (apenas na 1ª execução do dia)
    verificar_e_enviar_status_diario()
    
    # 2. Executa a varredura normal de promoções
    historico = carregar_historico()
    
    for feed_url in FEEDS:
        try:
            feed = feedparser.parse(feed_url)
            nome_fonte = feed.feed.get("title", "Portal de Viagens")
            
            for entry in feed.entries[:5]:
                link = entry.link
                if link in historico:
                    continue
                    
                titulo = entry.title
                resumo = entry.summary if 'summary' in entry else titulo
                
                analise = analisar_com_gemini(titulo, resumo, nome_fonte)
                
                if analise and analise.get("vale_a_pena") and analise.get("origem_valida", True):
                    emoji_tipo = "🏨" if analise.get("tipo") == "Resort" else "✈️"
                    mensagem = (
                        f"🚨 **SUPER PROMOÇÃO DETECTADA!** 🚨\n"
                        f"📡 *Fonte:* {nome_fonte}\n"
                        f"🏷️ *Categoria:* {analise.get('tipo', 'Viagem')} {emoji_tipo}\n\n"
                        f"📍 **Destino/Hotel:** {analise.get('destino_ou_hotel')}\n"
                        f"💰 **Preço/Diária:** {analise.get('preco')}\n"
                        f"💡 **Análise Gemini:** {analise.get('motivo')}\n\n"
                        f"🔗 [Clique aqui para ver a oferta]({link})"
                    )
                    enviar_telegram(mensagem)
                
                historico.append(link)
        except Exception as e:
            print(f"Erro no feed {feed_url}: {e}")

    # Mantém apenas os últimos 200 links salvos para evitar acúmulo no JSON
    salvar_json(ARQUIVO_HISTORICO, historico[-200:])

if __name__ == "__main__":
    checar_promocoes()
