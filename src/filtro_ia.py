"""
Camada 2: filtro semantico via API do Google Gemini (camada gratuita).

So roda no que sobrou da camada 1. Usa Gemini Flash-Lite, que tem cota
gratuita generosa no Google AI Studio (sem cartao de credito) e e rapido
o bastante para uma tarefa de classificacao com criterio claro.

Se a chamada falhar, a vaga passa (fail-open). E melhor voce receber uma
vaga duvidosa do que perder uma boa por causa de instabilidade de rede ou
limite de cota gratuita.
"""
import json
import re
import time

import requests

import config

URL_API = (
    "https://generativelanguage.googleapis.com/v1beta/models/"
    "{modelo}:generateContent"
)
MODELO = "gemini-3.5-flash-lite"

# Camada gratuita do Gemini limita requisicoes por minuto. Uma pequena
# pausa entre chamadas evita estourar o limite (HTTP 429) no meio de uma
# execucao com varias vagas para avaliar.
PAUSA_ENTRE_CHAMADAS_SEGUNDOS = 4.1

# Erro passageiro da IA: tenta de novo antes de desistir.
TENTATIVAS = 3
ESPERA_RETENTATIVA_SEGUNDOS = 15

# Disjuntor: quantos 429 (cota) SEGUIDOS ate desistir de chamar a IA pelo
# resto desta execucao. Se a cota estourou, as proximas centenas de vagas
# tambem vao bater 429 - e so desperdicio continuar tentando uma por uma.
# As vagas que sobrarem ficam retidas (fail-closed) e sao reavaliadas na
# proxima execucao, sem nenhuma chamada a mais nesta.
LIMITE_429_SEGUIDOS = 3

# Fail-closed (decisao do Paulo, dez/2026): se a IA nao conseguir dar nota,
# a vaga NAO e enviada. Como so vagas enviadas entram no historico, ela
# volta a ser avaliada na proxima execucao.
NOTA_SEM_AVALIACAO = 0

INSTRUCAO = """Voce avalia vagas de emprego para um candidato especifico.

PERFIL DO CANDIDATO:
{perfil}

VAGA:
Titulo: {titulo}
Empresa: {empresa}
Local: {local}
Descricao: {descricao}

Responda APENAS com um objeto JSON, sem markdown, sem cercas de codigo,
sem texto antes ou depois, exatamente neste formato:

{{"nota": <inteiro de 0 a 10>, "motivo": "<uma frase curta em portugues>"}}

Criterio da nota:
0-3  = incompativel (pleno, senior, especialista, lead ou acima; pede mais
       de 2 anos de experiencia; vaga fora do Brasil ou que exige fuso ou
       idioma nao-BR; exige ingles intermediario pra cima; stack central
       que o candidato nao domina; ou e apenas banco de talentos)
4-6  = parcialmente compativel (tem ressalva relevante)
7    = quase: stack bate, mas exige algo importante que o candidato nao tem
8-10 = encaixe real: stack central bate, senioridade bate, formato bate e
       nao ha requisito obrigatorio fora do perfil. SO de 8 se o candidato
       puder se candidatar hoje com chance concreta. Na duvida, de 7.

Senioridade: so junior, trainee, estagio ou vaga sem senioridade
especificada servem. "Pleno" no titulo ou como nivel da vaga e incompativel
(nota 0-3), mesmo sem anos explicitos. Se a vaga pedir anos de experiencia,
ate 2 anos ainda e boa aderencia; 3 anos ou mais derruba a nota.

Localizacao: o candidato mora em Joao Pessoa/PB. Servem: (a) vaga 100%
remota que contrata no Brasil; (b) presencial ou hibrida SOMENTE em Joao
Pessoa/PB. Presencial ou hibrida em qualquer outra cidade (inclusive
Recife, Campina Grande, Sao Paulo, Curitiba) = nota 0-3. Se o modelo de
trabalho nao estiver claro, nota no maximo 7. Vaga aberta ao "mundo todo"
mas de empresa estrangeira so serve se contratar no Brasil.

Estagio: o candidato conclui a graduacao em 12/2026, entao estagio que exige
matricula ativa em 2027 ou formatura de 2027 em diante = nota 0-3.

Ingles: o candidato tem so nivel basico, entao exigencia de ingles
intermediario pra cima (intermediario, avancado, fluente ou conversacional)
derruba a nota.

Gaps do candidato (Java/Spring Boot, SQL Server, Angular, .NET/C#, PHP, Ruby/Rails,
Flutter/mobile nativo, Vue): se forem o requisito CENTRAL da vaga, a nota NAO
passa de 5. AWS/Azure/GCP, Kubernetes, CI/CD completo, Celery/Redis/filas,
microsservicos, LangChain/RAG/agentes ou Django como requisito OBRIGATORIO:
nota no maximo 7. Docker e Pytest o
candidato ja usou em projeto (nao sao gap). Citados de passagem ou como diferencial desejavel,
ignore. Stack central React, Next.js, Node.js, Python/FastAPI, TypeScript,
APIs REST, PostgreSQL ou MongoDB sustenta nota 8 ou mais, desde que
senioridade e localizacao batam e nao haja requisito obrigatorio fora do perfil.
"""


def _extrair_json(texto):
    """A resposta deveria ser JSON puro, mas as vezes vem embrulhada."""
    texto = texto.strip()
    texto = re.sub(r"^```(?:json)?", "", texto)
    texto = re.sub(r"```$", "", texto).strip()

    try:
        return json.loads(texto)
    except json.JSONDecodeError:
        pass

    # Ultima tentativa: achar o primeiro objeto JSON dentro do texto.
    match = re.search(r"\{.*?\}", texto, re.DOTALL)
    if match:
        try:
            return json.loads(match.group(0))
        except json.JSONDecodeError:
            return None
    return None


# Estatisticas da ultima execucao de filtrar(). O main le isto para o log de
# auditoria e para o alerta de saude da IA. Nao muda o que e aprovado.
ESTATISTICAS = {}

_ROTULO_FALHA = {
    "sem_chave": "GEMINI_API_KEY ausente",
    "ilegivel": "resposta ilegivel",
    "http_429": "HTTP 429 (limite de cota)",
    "cota_estourada": "cota estourada, disjuntor acionado (sem mais chamadas nesta execucao)",
}


def _zerar_estatisticas():
    ESTATISTICAS.clear()
    ESTATISTICAS.update(
        chamadas=0, falhas=0, erros_429=0, ultimo_erro=None,
        resultados=[], avaliacoes=[],
    )


def _avaliar_detalhado(vaga):
    """Retorna (nota, motivo, status). status e 'ok' ou o tipo da falha."""
    if not config.GEMINI_API_KEY:
        return NOTA_SEM_AVALIACAO, "IA sem chave configurada, vaga retida", "sem_chave"

    prompt = INSTRUCAO.format(
        perfil=config.PERFIL.strip(),
        titulo=vaga["titulo"],
        empresa=vaga["empresa"],
        local=vaga["local"],
        descricao=vaga["descricao"][:2500],
    )

    corpo = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {
            "temperature": 0,
            "maxOutputTokens": 200,
            "responseMimeType": "application/json",
        },
    }
    url = URL_API.format(modelo=MODELO)

    try:
        # Ate 3 tentativas para erros passageiros do SERVIDOR (sobrecarga
        # 503, erro 5xx) - isso tende a se resolver em segundos.
        #
        # 429 (cota) e tratado diferente: tentar de novo nao ajuda, porque
        # a cota gratuita nao volta em 15-30s. Repetir so desperdica tempo
        # e consome mais requisicoes de uma cota ja estourada. Por isso 429
        # falha na primeira tentativa, sem retry (ver tambem o disjuntor em
        # filtrar(), que para de chamar a API de vez quando a cota estoura).
        for tentativa in range(TENTATIVAS):
            resposta = requests.post(
                url,
                params={"key": config.GEMINI_API_KEY},
                json=corpo,
                timeout=45,
            )
            if resposta.status_code in (500, 502, 503, 504) and tentativa < TENTATIVAS - 1:
                print(f"    [IA] HTTP {resposta.status_code}, tentando de novo ({tentativa + 2}/{TENTATIVAS})...")
                time.sleep(ESPERA_RETENTATIVA_SEGUNDOS * (tentativa + 1))
                continue
            break
        resposta.raise_for_status()
        dados = resposta.json()

        candidatos = dados.get("candidates") or []
        texto = ""
        if candidatos:
            partes = candidatos[0].get("content", {}).get("parts", [])
            texto = "".join(parte.get("text", "") for parte in partes)

        analise = _extrair_json(texto)
        if not analise:
            return NOTA_SEM_AVALIACAO, "resposta da IA ilegivel, vaga retida para a proxima execucao", "ilegivel"

        nota = int(analise.get("nota", NOTA_SEM_AVALIACAO))
        motivo = str(analise.get("motivo", "")).strip() or "sem motivo informado"
        return max(0, min(10, nota)), motivo, "ok"

    except requests.HTTPError as erro:
        # Fail-closed: sem nota real, a vaga nao vai pro Telegram; fica
        # fora do historico e e reavaliada na proxima execucao.
        # Loga o corpo da resposta pra dar pra saber o motivo real (chave
        # invalida, cota gratuita esgotada, modelo indisponivel etc.).
        # Nao loga str(erro): o requests inclui a URL completa na mensagem,
        # e a URL desta API carrega a chave como query param.
        codigo = erro.response.status_code
        print(f"    [IA] HTTP {codigo} - corpo: {erro.response.text[:300]}")
        return NOTA_SEM_AVALIACAO, f"IA indisponivel (HTTP {codigo}), vaga retida para a proxima execucao", f"http_{codigo}"
    except Exception as erro:
        return (
            NOTA_SEM_AVALIACAO,
            f"IA indisponivel ({type(erro).__name__}), vaga retida para a proxima execucao",
            f"erro_{type(erro).__name__}",
        )


def avaliar(vaga):
    """Retorna (nota: int, motivo: str)."""
    nota, motivo, _ = _avaliar_detalhado(vaga)
    return nota, motivo


def _resumir(vaga, nota, motivo, aprovada, status):
    return {
        "titulo": vaga["titulo"][:90],
        "empresa": vaga["empresa"][:40],
        "fonte": vaga["fonte"],
        "url": vaga["url"],
        "nota": nota,
        "aprovada": aprovada,
        "motivo": motivo[:160],
        "ia_ok": status == "ok",
    }


def filtrar(vagas):
    """Avalia cada vaga e devolve apenas as que batem a nota minima."""
    _zerar_estatisticas()
    aprovadas = []
    seguidos_429 = 0
    cota_estourada = False

    for indice, vaga in enumerate(vagas):
        if cota_estourada:
            # Disjuntor acionado: nao chama mais a API nesta execucao.
            # A vaga fica retida (fail-closed), sem gastar nenhuma
            # requisicao a mais numa cota ja estourada.
            nota, motivo, status = (
                NOTA_SEM_AVALIACAO,
                "cota da IA estourada nesta execucao, vaga retida para a proxima",
                "cota_estourada",
            )
        else:
            if indice > 0:
                # Respeita o limite de requisicoes por minuto da cota gratuita.
                time.sleep(PAUSA_ENTRE_CHAMADAS_SEGUNDOS)
            nota, motivo, status = _avaliar_detalhado(vaga)

        vaga["nota"] = nota
        vaga["motivo"] = motivo

        ESTATISTICAS["chamadas"] += 1
        ESTATISTICAS["resultados"].append(status == "ok")
        if status != "ok":
            ESTATISTICAS["falhas"] += 1
            ESTATISTICAS["ultimo_erro"] = _ROTULO_FALHA.get(status, status)
            if status == "http_429":
                ESTATISTICAS["erros_429"] += 1
                seguidos_429 += 1
                if seguidos_429 >= LIMITE_429_SEGUIDOS and not cota_estourada:
                    cota_estourada = True
                    restantes = len(vagas) - indice - 1
                    print(
                        f"    [IA] {LIMITE_429_SEGUIDOS} erros 429 seguidos - "
                        f"cota estourada, parando de chamar a IA "
                        f"({restantes} vaga(s) restante(s) ficam retidas)"
                    )
            elif status != "cota_estourada":
                seguidos_429 = 0

        aprovada = nota >= config.NOTA_MINIMA
        ESTATISTICAS["avaliacoes"].append(_resumir(vaga, nota, motivo, aprovada, status))

        if aprovada:
            aprovadas.append(vaga)
            print(f"    [{nota}/10] OK   {vaga['titulo'][:60]} - {motivo}")
        else:
            print(f"    [{nota}/10] nao  {vaga['titulo'][:60]} - {motivo}")

    # Melhores primeiro.
    aprovadas.sort(key=lambda v: v.get("nota", 0), reverse=True)
    print(f"  aprovadas pela IA: {len(aprovadas)} de {len(vagas)}")
    return aprovadas
