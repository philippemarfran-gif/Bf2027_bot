import os
import json
import requests
import feedparser
from google import genai

# Puxa as credenciais cadastradas nos Secrets do GitHub
TELEGRAM_TOKEN = os.environ.get("TELEGRAM_TOKEN")
CHAT_ID = os.environ.get("CHAT_ID")
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY")

ORIGENS_ACEITAS = ["RIO", "GIG", "SDU", "GRU", "CGH"]
TETO_NACIONAL = 600.0
TETO_INTERNACIONAL = 2800.0

client = genai.Client(api_key=GEMINI_API_KEY)

FEEDS = [
    "https://www.melhoresdestinos.com.br/feed",
    "https://www.passagensimperdiveis.com.br/feed/",
    "https://www.voenapromo.com.br/feed/",
    "https://www.melhorescartoes.com.br/feed",
    "https://www.melhoresviagens.com.br/feed/"
]

ARQUIVO_HISTORICO = "enviados.json"

def carregar_historico():
    if os.path.exists(ARQUIVO_HISTORICO):
        try:
            with open(ARQUIVO_HISTORICO, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return []
    return []

def salvar_historico(historico):
    historico_recente = historico[-200:]
    with open(ARQUIVO_HISTORICO, "w", encoding="utf-8") as f:
        json.dump(historico_recente, f, ensure_ascii=False, indent=2)

def enviar_telegram(texto):
    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
    payload = {
        "chat_id": CHAT_ID,
        "text": texto,
        "parse_mode": "Markdown"
    }
    try:
        requests.post(url, data=payload, timeout=10)
    except Exception as e:
        print(f"Erro ao enviar no Telegram: {e}")

def analisar_com_gemini(titulo, resumo, nome_fonte):
    prompt = f"""
    Você é um especialista em identificar 'Bug Fares' e super promoções de passagens aéreas e viagens na Black Friday.
    
    Analise esta postagem de oferta publicada pelo site '{nome_fonte}':
    - Título: {titulo}
    - Resumo: {resumo}
    
    Filtros do Usuário:
    - Origens de saída aceitas: {ORIGENS_ACEITAS}
    - Teto máximo para voo Nacional (Ida e Volta): R$ {TETO_NACIONAL}
    - Teto máximo para voo Internacional (Ida e Volta): R$ {TETO_INTERNACIONAL}
    
    Responda EXATAMENTE em formato JSON com a seguinte estrutura:
    {{
        "vale_a_pena": true ou false,
        "origem_valida": true ou false,
        "destino": "Nome do Destino",
        "preco": "Preço encontrado ou 'Não informado'",
        "motivo": "Resumo em 1 frase curta do porquê a oferta é excelente ou se é comum"
    }}
    """
    try:
        response = client.models.generate_content(
            model="gemini-2.5-pro",
            contents=prompt,
            config={"response_mime_type": "application/json"}
        )
        return json.loads(response.text)
    except Exception as e:
        print(f"Erro no Gemini: {e}")
        return None

def checar_promocoes():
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
                
                if analise and analise.get("vale_a_pena") and analise.get("origem_valida"):
                    mensagem = (
                        f"🚨 **SUPER PROMOÇÃO DETECTADA!** 🚨\n"
                        f"📡 *Fonte:* {nome_fonte}\n\n"
                        f"📍 **Destino:** {analise.get('destino')}\n"
                        f"💰 **Preço:** {analise.get('preco')}\n"
                        f"💡 **Análise Gemini:** {analise.get('motivo')}\n\n"
                        f"🔗 [Clique aqui para ver a oferta]({link})"
                    )
                    enviar_telegram(mensagem)
                
                historico.append(link)
        except Exception as e:
            print(f"Erro no feed {feed_url}: {e}")

    salvar_historico(historico)


if __name__ == "__main__":
    enviar_telegram("🤖 **TESTE DE CONEXÃO DO BOT!**\n\nSe você recebeu esta mensagem, a integração com o Telegram e o GitHub Actions está 100% funcionando!")
    checar_promocoes()
