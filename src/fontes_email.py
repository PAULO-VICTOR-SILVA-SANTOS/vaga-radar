"""
Fonte extra: alertas de vaga que chegam por e-mail.

Le a caixa do Gmail via IMAP, filtra os remetentes conhecidos de alerta de
vaga (LinkedIn, Gupy, Indeed, etc) e extrai os links das vagas.

POR QUE ISSO VALE A PENA
LinkedIn e Gupy nao tem feed publico, mas mandam alerta por e-mail. Ler o
proprio e-mail e legitimo e nao burla termo de uso de ninguem.

SEGURANCA
Este modulo usa SENHA DE APP, nao a senha da sua conta. Senha de app e
revogavel a qualquer momento sem trocar sua senha principal.
Por padrao ele NAO roda no GitHub Actions (veja EMAIL_ATIVO no config).

HOTMAIL / OUTLOOK
A Microsoft desativou IMAP com senha em contas pessoais. Configure no
Outlook um encaminhamento automatico dos e-mails de vaga para o Gmail e
leia tudo por um canal so.
"""
import email
import email.utils
import hashlib
import html
import imaplib
import re
from datetime import datetime, timedelta, timezone
from email.header import decode_header, make_header

import config


def _extrair_data_publicacao(mensagem):
    """Usa o cabecalho Date do proprio e-mail como data de publicacao."""
    bruta = mensagem.get("Date")
    if not bruta:
        return None
    try:
        data = email.utils.parsedate_to_datetime(bruta)
        if data.tzinfo is None:
            data = data.replace(tzinfo=timezone.utc)
        return data.astimezone(timezone.utc).isoformat()
    except (ValueError, TypeError):
        return None

SERVIDOR_IMAP = "imap.gmail.com"
PORTA_IMAP = 993


def _decodificar_assunto(bruto):
    """Assunto de e-mail vem codificado em MIME. Isso normaliza."""
    if not bruto:
        return ""
    try:
        return str(make_header(decode_header(bruto)))
    except Exception:
        return str(bruto)


def _extrair_texto(mensagem):
    """Pega o corpo do e-mail, preferindo texto puro sobre HTML."""
    texto_puro = ""
    texto_html = ""

    if mensagem.is_multipart():
        for parte in mensagem.walk():
            tipo = parte.get_content_type()
            disposicao = str(parte.get("Content-Disposition") or "")

            if "attachment" in disposicao:
                continue

            try:
                carga = parte.get_payload(decode=True)
                if not carga:
                    continue
                charset = parte.get_content_charset() or "utf-8"
                conteudo = carga.decode(charset, errors="replace")
            except Exception:
                continue

            if tipo == "text/plain":
                texto_puro += conteudo
            elif tipo == "text/html":
                texto_html += conteudo
    else:
        try:
            carga = mensagem.get_payload(decode=True)
            charset = mensagem.get_content_charset() or "utf-8"
            conteudo = carga.decode(charset, errors="replace") if carga else ""
        except Exception:
            conteudo = ""

        if mensagem.get_content_type() == "text/html":
            texto_html = conteudo
        else:
            texto_puro = conteudo

    return texto_puro, texto_html


def _limpar_html(html_bruto):
    """Remove script, style e tags, deixando o texto legivel."""
    if not html_bruto:
        return ""
    texto = re.sub(r"<script.*?</script>", " ", html_bruto, flags=re.DOTALL | re.I)
    texto = re.sub(r"<style.*?</style>", " ", texto, flags=re.DOTALL | re.I)
    texto = re.sub(r"<[^>]+>", " ", texto)
    texto = texto.replace("&nbsp;", " ").replace("&amp;", "&")
    texto = texto.replace("&lt;", "<").replace("&gt;", ">").replace("&#39;", "'")
    return re.sub(r"\s+", " ", texto).strip()


_REGEX_LINKEDIN_JOB_ID = (
    re.compile(r"/jobs/view/(\d+)"),
    re.compile(r"[?&](?:currentJobId|jobId)=(\d+)"),
)


def _id_vaga_linkedin(link):
    """ID numerico da vaga dentro de um link do LinkedIn, ou None se o
    link nao aponta pra uma vaga (e sim pra outra pagina do LinkedIn)."""
    for regex in _REGEX_LINKEDIN_JOB_ID:
        match = regex.search(link)
        if match:
            return match.group(1)
    return None


_TEXTOS_LINK_GENERICOS = {
    "ver vaga", "veja a vaga", "ver a vaga", "candidate-se", "candidatar-se",
    "candidate-se agora", "apply now", "apply", "view job", "see job",
    "saiba mais", "clique aqui", "click here", "more details",
    "ver detalhes", "ver mais", "job details", "learn more",
}


def _extrair_links(html_bruto, texto_puro):
    """
    Pega os links de vaga do e-mail, junto com o texto do proprio link.

    Alertas costumam usar link de rastreio que redireciona para a vaga real.
    Guardamos o link como veio: abrir no navegador leva ao destino certo.

    Um alerta digest (ex: Indeed) agrega varias vagas diferentes num so
    e-mail. O texto de cada link (o titulo da vaga daquele link especifico)
    e mais especifico que o assunto do e-mail inteiro - guardamos os dois
    pra decidir depois qual usar como titulo de cada vaga.

    O HTML do e-mail escapa "&" como "&amp;" dentro do href (exigencia do
    proprio HTML). Sem desfazer isso, a URL guardada fica com "&amp;" no
    lugar de "&" - ai o Telegram escapa de novo (vira "&amp;amp;") e o link
    quebra ao clicar. html.unescape() desfaz isso antes de guardar a URL.
    """
    candidatos = []

    for match in re.finditer(
        r'<a[^>]+href=["\'](https?://[^"\']+)["\'][^>]*>(.*?)</a>',
        html_bruto or "", re.I | re.S,
    ):
        candidatos.append((html.unescape(match.group(1)), _limpar_html(match.group(2))))

    for match in re.finditer(r'https?://[^\s<>"\']+', texto_puro or ""):
        candidatos.append((html.unescape(match.group(0)), ""))

    # Descarta link de rodape que nao e vaga.
    ruido = (
        "unsubscribe", "descadastr", "optout", "opt-out", "preferences",
        "preferencias", "privacy", "privacidade", "termos", "terms",
        "help.", "ajuda.", "settings", "configurac", "facebook.com",
        "twitter.com", "instagram.com", "youtube.com", "apps.apple.com",
        "play.google.com", "mailto:",
    )

    limpos = []
    vistos = set()
    for link, texto_link in candidatos:
        minusculo = link.lower()
        if any(r in minusculo for r in ruido):
            continue

        # O alerta do LinkedIn traz, no mesmo e-mail, varios links que NAO
        # sao a vaga: "gerenciar alertas", propaganda do Premium, widgets
        # etc. A lista de ruido acima nao cobre isso (sao paginas legitimas
        # do proprio linkedin.com, so que nao sao a vaga). Como todo link
        # de vaga real do LinkedIn carrega o ID da vaga no path ou na query
        # (/jobs/view/<id> ou ?currentJobId=<id>), qualquer link do
        # linkedin.com que NAO tenha esse ID e descartado aqui - evita que
        # esse tipo de link vire uma "vaga" falsa avaliada pela IA.
        if "linkedin.com" in minusculo and _id_vaga_linkedin(link) is None:
            continue

        link = link.rstrip(").,;'\"")
        if link in vistos:
            continue
        vistos.add(link)
        limpos.append((link, texto_link))

    return limpos


def _titulo_do_link(texto_link, assunto):
    """
    Prefere o texto do proprio link como titulo (mais especifico num
    alerta digest com varias vagas); cai pro assunto do e-mail quando o
    texto do link e vazio ou generico demais ("Ver vaga", "Apply now").
    """
    texto = (texto_link or "").strip()
    if len(texto) >= 8 and texto.lower() not in _TEXTOS_LINK_GENERICOS:
        return texto[:200]
    return assunto[:200] or "Vaga por e-mail"


def _url_canonica(link):
    """
    Reduz o link ao que realmente identifica a vaga, descartando parametros
    de rastreio voláteis.

    Alertas por e-mail (sobretudo o LinkedIn) usam um link de rastreio
    diferente A CADA E-MAIL mesmo quando e a MESMA vaga (trackingId, refId,
    trk etc. mudam, o destino nao). Se o ID de deduplicacao usasse o link
    cru, a mesma vaga voltaria a cada novo alerta - e foi exatamente isso
    que aconteceu: 7 e-mails do LinkedIn pra mesma vaga viraram 7 "vagas"
    diferentes, enviadas todas na mesma execucao.

    LinkedIn: a URL sempre traz o ID numerico da vaga no path
    ("/jobs/view/4015384721/..."), que e estavel - e isso que usamos.
    Outras fontes: removemos query string e fragmento (onde mora a maior
    parte do rastreio) e ficamos com esquema+dominio+caminho.
    """
    minusculo = link.lower()

    if "linkedin.com" in minusculo:
        id_vaga = _id_vaga_linkedin(link)
        if id_vaga:
            return f"linkedin:{id_vaga}"

    sem_fragmento = link.split("#", 1)[0]
    sem_query = sem_fragmento.split("?", 1)[0]
    return sem_query.rstrip("/").lower()


def _fazer_id(link):
    return hashlib.sha1(_url_canonica(link).encode("utf-8")).hexdigest()[:16]


def _identificar_plataforma(remetente, links):
    """Descobre de qual plataforma veio, para mostrar na notificacao."""
    tudo = (remetente + " " + " ".join(links)).lower()
    mapa = {
        "linkedin": "LinkedIn",
        "gupy": "Gupy",
        "indeed": "Indeed",
        "glassdoor": "Glassdoor",
        "vagas.com": "Vagas.com",
        "catho": "Catho",
        "infojobs": "InfoJobs",
        "programathor": "Programathor",
        "trampos": "Trampos.co",
        "remotar": "Remotar",
        "inhire": "InHire",
        "solides": "Solides",
    }
    for chave, nome in mapa.items():
        if chave in tudo:
            return nome
    return "E-mail"


def _montar_busca_imap():
    """
    Monta o criterio de busca IMAP.

    IMAP nao aceita OR com muitos termos de forma legivel, entao fazemos
    uma busca por data e filtramos os remetentes no Python. E mais simples
    de manter e a diferenca de performance e irrelevante nesse volume.
    """
    desde = datetime.now() - timedelta(days=config.EMAIL_DIAS_ATRAS)
    return f'(SINCE "{desde.strftime("%d-%b-%Y")}")'


def buscar():
    """
    Le a caixa e devolve vagas no mesmo formato das outras fontes.
    Uma falha aqui nao pode derrubar o resto do pipeline.
    """
    if not config.EMAIL_ATIVO:
        return []

    if not config.EMAIL_USUARIO or not config.EMAIL_SENHA_APP:
        print("  E-mail: credenciais nao configuradas, pulando")
        return []

    conexao = None
    try:
        conexao = imaplib.IMAP4_SSL(SERVIDOR_IMAP, PORTA_IMAP)
        conexao.login(config.EMAIL_USUARIO, config.EMAIL_SENHA_APP)
        conexao.select(config.EMAIL_PASTA, readonly=True)

        estado, resultado = conexao.search(None, _montar_busca_imap())
        if estado != "OK":
            print("  E-mail: busca IMAP falhou")
            return []

        ids = resultado[0].split()
        if not ids:
            print("  E-mail: nenhuma mensagem no periodo")
            return []

        # Mais recentes primeiro, com teto para nao demorar demais.
        ids = ids[::-1][: config.EMAIL_MAX_MENSAGENS]

        vagas = []
        remetentes_conhecidos = [r.lower() for r in config.EMAIL_REMETENTES]
        encaminhadores = [r.lower() for r in getattr(config, "EMAIL_ENCAMINHADORES", [])]
        lidas = 0

        for id_msg in ids:
            estado, dados = conexao.fetch(id_msg, "(RFC822)")
            if estado != "OK" or not dados or not dados[0]:
                continue

            mensagem = email.message_from_bytes(dados[0][1])
            remetente = str(mensagem.get("From", "")).lower()

            encaminhado = any(r in remetente for r in encaminhadores)

            # So processa remetentes da lista (ou encaminhamentos do Hotmail).
            if not encaminhado and not any(r in remetente for r in remetentes_conhecidos):
                continue

            assunto = _decodificar_assunto(mensagem.get("Subject", ""))
            texto_puro, texto_html = _extrair_texto(mensagem)

            # Encaminhado: so vale se o alerta original veio de uma plataforma
            # conhecida (o remetente original aparece no corpo do e-mail).
            if encaminhado:
                cabecalho = (texto_puro or texto_html or "")[:3000].lower()
                if not any(r in cabecalho for r in remetentes_conhecidos):
                    continue
                remetente = remetente + " " + cabecalho[:500]

            lidas += 1
            corpo = _limpar_html(texto_html) or texto_puro
            links = _extrair_links(texto_html, texto_puro)

            if not links:
                continue

            plataforma = _identificar_plataforma(remetente, [url for url, _ in links])
            data_publicacao = _extrair_data_publicacao(mensagem)

            # Um alerta traz varias vagas. Cada link vira um candidato,
            # e as camadas de filtro decidem o que presta.
            for link, texto_link in links[: config.EMAIL_MAX_LINKS_POR_EMAIL]:
                vagas.append({
                    "id": _fazer_id(link),
                    "titulo": _titulo_do_link(texto_link, assunto),
                    "empresa": plataforma,
                    "local": "ver na vaga",
                    "descricao": corpo[:4000],
                    "url": link,
                    "fonte": f"E-mail ({plataforma})",
                    "data_publicacao": data_publicacao,
                })

        print(f"  E-mail: {lidas} alertas lidos, {len(vagas)} links extraidos")
        return vagas

    except imaplib.IMAP4.error as erro:
        print(f"  E-mail: FALHOU no login ou na busca ({erro})")
        print("    Verifique: verificacao em duas etapas ativa e senha de app valida")
        return []
    except Exception as erro:
        print(f"  E-mail: FALHOU ({type(erro).__name__}: {erro})")
        return []
    finally:
        if conexao is not None:
            try:
                conexao.close()
            except Exception:
                pass
            try:
                conexao.logout()
            except Exception:
                pass
