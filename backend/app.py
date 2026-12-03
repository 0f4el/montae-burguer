import os
import re
import sys
from datetime import datetime, timedelta, timezone
from functools import wraps
from pathlib import Path

# Garante que a pasta backend esteja no path de imports mesmo ao rodar da raiz
BACKEND_DIR = Path(__file__).resolve().parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from dotenv import load_dotenv
from flask import Flask, jsonify, redirect, render_template, request, send_from_directory, session, url_for
from flask_cors import CORS
from flask_caching import Cache
from flask_compress import Compress
from sqlalchemy import func, or_

from models import (
    STATUS_AGUARDANDO_APROVACAO,
    STATUS_AGUARDANDO_PAGAMENTO,
    STATUS_CANCELADO,
    STATUS_EXPIRADO,
    STATUS_KANBAN,
    Configuracao,
    ItemPedido,
    Pedido,
    agora_utc,
    db,
    format_iso_utc,
)
from payments import consultar_pagamento_infinitepay, criar_checkout_infinitepay

load_dotenv()

BACKEND_DIR = Path(__file__).resolve().parent
FRONTEND_DIR = BACKEND_DIR.parent / "frontend"
INSTANCE_DIR = BACKEND_DIR / "instance"
INSTANCE_DIR.mkdir(exist_ok=True)

app = Flask(
    __name__,
    static_folder=str(FRONTEND_DIR),
    static_url_path="",
    template_folder=str(BACKEND_DIR / "templates"),
    instance_path=str(INSTANCE_DIR),
)
app.config["SECRET_KEY"] = os.getenv("SECRET_KEY", "troque-esta-chave-em-producao")

database_url = os.getenv(
    "DATABASE_URL",
    "sqlite:///" + (INSTANCE_DIR / "montae.db").as_posix(),
)
# Render fornece URLs do Postgres iniciando com postgres://, mas o SQLAlchemy 1.4+ exige postgresql://
if database_url.startswith("postgres://"):
    database_url = database_url.replace("postgres://", "postgresql://", 1)

app.config["SQLALCHEMY_DATABASE_URI"] = database_url
app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False
app.config["SQLALCHEMY_ENGINE_OPTIONS"] = {
    "pool_pre_ping": True,
    "pool_recycle": 280,
    "pool_timeout": 30,
    "pool_size": 5,
    "max_overflow": 2,
}
app.config["SESSION_COOKIE_HTTPONLY"] = True
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"

db.init_app(app)
CORS(app, supports_credentials=True)

# Otimizações de performance e redução de Egress
cache = Cache(app, config={
    'CACHE_TYPE': 'SimpleCache',
    'CACHE_DEFAULT_TIMEOUT': 60,
})
Compress(app)  # Compressão GZIP automática (reduz ~70% do tráfego)

ADMIN_PASSWORD = os.getenv("ADMIN_PASSWORD", "montaeadmin")


def restaurante_aberto(dt=None):
    """
    Verifica se o restaurante está aberto para pedidos.
    Controlado diretamente pelo painel administrativo (Horário de Funcionamento Ativado / Desativado):
    - Ativado (padrão): Clientes podem fazer pedidos normalmente.
    - Desativado: Restaurante fechado para novos pedidos, exibe mensagem explicativa.
    """
    config_ativo = Configuracao.get("horario_funcionamento_ativo", None)
    if config_ativo is not None:
        ativo = config_ativo.lower() in ("true", "1", "yes")
    else:
        # Compatibilidade com configuração legada
        ignorar = Configuracao.get("ignorar_horario_funcionamento", None)
        if ignorar is not None:
            ativo = ignorar.lower() in ("true", "1", "yes")
        else:
            ativo = True  # Padrão: Aberto / Ativado

    if not ativo:
        mensagem = (
            "O restaurante está fechado para pedidos no momento. "
            "Nosso horário de funcionamento está temporariamente desativado para novos pedidos. "
            "Por favor, volte mais tarde ou entre em contato pelo nosso WhatsApp!"
        )
        return False, mensagem

    return True, ""


def expirar_pedidos_pendentes_antigos(minutos=60):
    """
    Marca como 'expirado' pedidos com status 'aguardando_pagamento'
    que foram criados há mais de `minutos` minutos (padrão: 60).
    Executa a expiração diretamente via UPDATE no banco de dados para evitar carregar objetos em memória.
    """
    try:
        limite = agora_utc() - timedelta(minutes=minutos)
        atualizados = (
            Pedido.query.filter(
                Pedido.status == STATUS_AGUARDANDO_PAGAMENTO,
                Pedido.pago == False,  # noqa: E712
                Pedido.criado_em <= limite,
            ).update(
                {"status": STATUS_EXPIRADO, "atualizado_em": agora_utc()},
                synchronize_session=False,
            )
        )
        if atualizados:
            db.session.commit()
    except Exception as exc:
        print(f"Erro ao expirar pedidos antigos: {exc}")
        db.session.rollback()

_ultima_revalidacao_em = None


def registrar_metadados_infinitepay(pedido, transaction_nsu=None, invoice_slug=None):
    """Salva identificadores da InfinitePay sem sobrescrever valores já preenchidos."""
    if not pedido:
        return
    alterado = False
    if transaction_nsu and not pedido.transaction_nsu:
        pedido.transaction_nsu = transaction_nsu
        alterado = True
    if invoice_slug and not pedido.invoice_slug:
        pedido.invoice_slug = invoice_slug
        alterado = True
    if alterado:
        pedido.atualizado_em = agora_utc()
        db.session.commit()


def revalidar_pagamentos_pendentes(minutos_min=1, minutos_max=1440, cooldown_segundos=0):
    """
    Rede de segurança: re-consulta a InfinitePay para pedidos não pagos
    (aguardando pagamento ou expirados recentemente) que já possuem
    order_nsu, transaction_nsu e invoice_slug salvos.
    """
    global _ultima_revalidacao_em
    try:
        agora = agora_utc()
        if cooldown_segundos and _ultima_revalidacao_em is not None:
            if (agora - _ultima_revalidacao_em).total_seconds() < cooldown_segundos:
                return
        _ultima_revalidacao_em = agora

        limite_recente = agora - timedelta(minutes=minutos_min)
        limite_antigo = agora - timedelta(minutes=minutos_max)

        pedidos = (
            Pedido.query.filter(
                Pedido.status.in_([STATUS_AGUARDANDO_PAGAMENTO, STATUS_EXPIRADO]),
                Pedido.pago == False,  # noqa: E712
                Pedido.order_nsu.isnot(None),
                Pedido.transaction_nsu.isnot(None),
                Pedido.invoice_slug.isnot(None),
                Pedido.criado_em >= limite_antigo,
                Pedido.criado_em <= limite_recente,
            )
            .order_by(Pedido.criado_em.desc())
            .limit(5)
            .all()
        )

        for pedido in pedidos:
            try:
                pagamento, falha = consultar_pagamento_infinitepay(
                    pedido.order_nsu, pedido.transaction_nsu, pedido.invoice_slug
                )
                if not falha and pagamento and pagamento.get("paid"):
                    ativar_pedido_pago(pedido, pagamento.get("capture_method") or "pix")
                    print(f"[Polling] Pagamento confirmado para pedido #{pedido.id} ({pedido.order_nsu}).")
            except Exception as exc:
                print(f"[Polling] Erro ao verificar pedido #{pedido.id}: {exc}")
    except Exception as exc:
        print(f"[Polling] Erro geral na revalidação de pagamentos: {exc}")


def somente_digitos(valor):
    return re.sub(r"\D", "", str(valor or ""))


def erro(mensagem, status=400):
    return jsonify({"detail": mensagem}), status


def login_admin_obrigatorio(view):
    @wraps(view)
    def wrapper(*args, **kwargs):
        if not session.get("admin"):
            if request.path.startswith("/api/"):
                return erro("Não autorizado.", 401)
            return redirect(url_for("admin_login"))
        return view(*args, **kwargs)

    return wrapper


def ativar_pedido_pago(pedido, capture_method=None):
    if capture_method:
        pedido.captura_pagamento = capture_method
        pedido.forma_pagamento = (
            "PIX (PAGO E CONFIRMADO)"
            if capture_method == "pix"
            else "PAGAMENTO ONLINE (PAGO E CONFIRMADO)"
        )

    pedido.pago = True
    # Reativa pedido cancelado, expirado ou aguardando pagamento quando o pagamento é confirmado
    if pedido.status in (STATUS_AGUARDANDO_PAGAMENTO, STATUS_EXPIRADO, STATUS_CANCELADO):
        pedido.status = STATUS_AGUARDANDO_APROVACAO
        pedido.atualizado_em = agora_utc()

    db.session.commit()
    return pedido


import unicodedata

TABELA_PRECOS_ADICIONAIS = {
    # Extras do Hambúrguer
    "blend 120g": 10.00,
    "blend 120g (carne extra)": 10.00,
    "carne extra": 10.00,
    "batata frita 100g": 7.90,
    "ovo extra": 4.00,
    "bacon extra": 5.00,
    "queijo cheddar extra": 4.00,
    "queijo mussarela extra": 4.00,
    "queijo prato extra": 4.00,
    "onion rings extra": 4.00,
    "cebola chapeada extra": 3.00,
    "cebola caramelizada extra": 3.50,
    "baconese extra": 3.00,
    "maionese temperada extra": 3.00,
    
    # Bebidas
    "coca-cola 1l": 12.00,
    "coca cola 1l": 12.00,
    "coca-cola zero 1l": 12.00,
    "coca cola zero 1l": 12.00,
    "guarana antarctica 1l": 10.00,
    "guaraná antarctica 1l": 10.00,
    "h2oh! limoneto 350ml": 9.00,
    "h2oh limoneto 350ml": 9.00,
    "h2oh! limoneto 350 ml": 9.00,
    "h2oh limoneto 350 ml": 9.00,
    "mate couro 1l": 9.00,
    "suco lata (uva)": 8.00,
    "suco lata uva": 8.00,
    "suco lata (manga)": 8.00,
    "suco lata manga": 8.00,
    "suco lata (pêssego)": 8.00,
    "suco lata (pessego)": 8.00,
    "suco lata pessego": 8.00,
    "suco caixinha 250ml (uva)": 5.00,
    "suco caixinha 250ml uva": 5.00,
    "suco caixinha 250 ml (uva)": 5.00,
    "suco caixinha 250 ml uva": 5.00,
    "suco caixinha 250ml (manga)": 5.00,
    "suco caixinha 250ml manga": 5.00,
    "suco caixinha 250 ml (manga)": 5.00,
    "suco caixinha 250 ml manga": 5.00,
    "suco caixinha 250ml (goiaba)": 5.00,
    "suco caixinha 250ml goiaba": 5.00,
    "suco caixinha 250 ml (goiaba)": 5.00,
    "suco caixinha 250 ml goiaba": 5.00,
    "refrigerante guarana 250ml": 3.50,
    "refrigerante guaraná 250ml": 3.50,
    "guarana 250ml": 3.50,
    "guaraná 250ml": 3.50,
}

def normalizar_chave_adicional(texto):
    if not texto:
        return ""
    t = unicodedata.normalize('NFKD', texto).encode('ASCII', 'ignore').decode('ASCII')
    t = re.sub(r'[^\w\s\d]', ' ', t.lower())
    return re.sub(r'\s+', ' ', t).strip()

TABELA_NORMALIZADA = {normalizar_chave_adicional(k): v for k, v in TABELA_PRECOS_ADICIONAIS.items()}

PRECO_BASE_COMBO = 29.90
PRECO_ITEM_TESTE = 1.00


def calcular_preco_adicionais(adicionais_str):
    """Calcula apenas o preço dos adicionais, sem incluir o preço base do combo"""
    if not adicionais_str or adicionais_str.strip().lower() in ("nenhum", ""):
        return 0.0

    preco_total = 0.0
    for part in adicionais_str.split(","):
        part = part.strip()
        if not part:
            continue
        match = re.match(r"^(\d+)\s*x\s*(.*)$", part, re.IGNORECASE)
        if match:
            qty = int(match.group(1))
            nome_extra = match.group(2).strip()
        else:
            qty = 1
            nome_extra = part.strip()
        
        # Busca direta ou normalizada
        preco_extra = TABELA_PRECOS_ADICIONAIS.get(nome_extra.lower())
        if preco_extra is None:
            preco_extra = TABELA_NORMALIZADA.get(normalizar_chave_adicional(nome_extra), 0.0)
        
        preco_total += qty * preco_extra
    return round(preco_total, 2)

def calcular_preco_unitario_item(titulo, adicionais_str):
    """Calcula o preço unitário do combo (base + adicionais)"""
    if "teste" in titulo.lower():
        return PRECO_ITEM_TESTE
    preco_base = PRECO_BASE_COMBO
    preco_adicionais = calcular_preco_adicionais(adicionais_str)
    return round(preco_base + preco_adicionais, 2)


def montar_itens(payload_itens):
    itens = []
    if not isinstance(payload_itens, list) or not payload_itens:
        raise ValueError("O pedido precisa ter ao menos um hambúrguer.")

    for bruto in payload_itens:
        quantidade = int(bruto.get("quantity") or bruto.get("quantidade") or 1)
        if quantidade <= 0:
            raise ValueError("Item do pedido com quantidade inválida.")

        adicionais = bruto.get("adicionais")
        if isinstance(adicionais, list):
            adicionais = ", ".join(str(item) for item in adicionais if item)

        titulo = str(bruto.get("title") or bruto.get("titulo") or "Combo Hambúrguer Artesanal").strip()
        adicionais_str = str(adicionais or "Nenhum").strip()
        
        # Calcula preço: (base × quantidade) + adicionais (fixo)
        if "teste" in titulo.lower():
            preco_base = PRECO_ITEM_TESTE
        else:
            preco_base = PRECO_BASE_COMBO
        
        preco_adicionais = calcular_preco_adicionais(adicionais_str)
        # Preço total já inclui quantidade multiplicada pela base + adicionais fixos
        preco_total_item = round((preco_base * quantidade) + preco_adicionais, 2)
        # Preço unitário para exibição (divide por quantidade para mostrar preço "por combo")
        preco_unitario_display = round(preco_total_item / quantidade, 2) if quantidade > 0 else preco_total_item

        itens.append(
            ItemPedido(
                titulo=titulo,
                quantidade=quantidade,
                preco=preco_unitario_display,  # Preço unitário para display no admin
                pao=str(bruto.get("pao") or ""),
                ponto=str(bruto.get("ponto") or ""),
                cebola=str(bruto.get("cebola") or ""),
                queijo=str(bruto.get("queijo") or ""),
                molho_gratis=str(bruto.get("molhoGratis") or bruto.get("molho_gratis") or ""),
                adicionais=adicionais_str,
                observacao=str(bruto.get("observacao") or ""),
            )
        )
    return itens


with app.app_context():
    db.create_all()
    # Migração: adiciona colunas transaction_nsu e invoice_slug se ainda não existirem (sem Alembic)
    try:
        from sqlalchemy import inspect, text
        inspector = inspect(db.engine)
        colunas = [col["name"] for col in inspector.get_columns("pedidos")]
        for coluna_nome in ("transaction_nsu", "invoice_slug"):
            if coluna_nome not in colunas:
                db.session.execute(text(f"ALTER TABLE pedidos ADD COLUMN {coluna_nome} VARCHAR(120)"))
                db.session.commit()
                print(f"Migração: coluna {coluna_nome} adicionada à tabela pedidos.")
    except Exception as exc:
        print(f"Migração de colunas InfinitePay ignorada (podem já existir): {exc}")
        db.session.rollback()


@app.get("/")
def home():
    return send_from_directory(FRONTEND_DIR, "index.html")


@app.get("/pagamento-sucesso.html")
def pagamento_sucesso():
    return send_from_directory(FRONTEND_DIR, "pagamento-sucesso.html")


@app.get("/admin/login")
def admin_login():
    if session.get("admin"):
        return redirect(url_for("admin_painel"))
    return render_template("admin_login.html", erro=None)


@app.post("/admin/login")
def admin_login_post():
    senha = (request.form.get("password") or "").strip()
    if senha != ADMIN_PASSWORD:
        return render_template("admin_login.html", erro="Senha incorreta."), 401
    session["admin"] = True
    return redirect(url_for("admin_painel"))


@app.post("/admin/logout")
def admin_logout():
    session.clear()
    return redirect(url_for("admin_login"))


@app.get("/admin")
@login_admin_obrigatorio
def admin_painel():
    return render_template("admin.html")


@app.get("/api/health")
def health():
    return {"status": "Servidor Flask do Montaê Burguer rodando com sucesso!"}


@app.get("/api/status-loja")
@cache.cached(timeout=10, query_string=True)  # Cache de 10 segundos
def status_loja():
    aberto, msg = restaurante_aberto()
    return jsonify({
        "aberto": aberto,
        "ativo": aberto,
        "mensagem": msg if not aberto else "Restaurante aberto para pedidos.",
    })


@app.post("/api/pedidos")
def criar_pedido():
    aberto, msg_fechado = restaurante_aberto()
    if not aberto:
        return erro(msg_fechado)

    data = request.get_json(silent=True) or {}
    nome = str(data.get("nome") or data.get("name") or "").strip()
    whatsapp = str(data.get("whatsapp") or data.get("phone") or "").strip()
    digits = somente_digitos(whatsapp)
    forma_entrega = str(data.get("forma_entrega") or data.get("deliveryType") or "").strip()
    forma_pagamento = str(data.get("forma_pagamento") or data.get("paymentMethod") or "").strip().lower()
    observacao = str(data.get("observacao") or data.get("notes") or "").strip()
    troco = str(data.get("troco") or "").strip()
    endereco = str(data.get("endereco") or data.get("address") or "").strip()
    itens_payload = data.get("hamburgueres") or data.get("itens") or data.get("cart") or []

    if not nome:
        return erro("Informe o nome do cliente.")
    if len(digits) != 11 or digits[2] != "9":
        return erro("Informe um WhatsApp válido no formato (DDD) 9 XXXX XXXX.")
    if forma_entrega not in ("Delivery", "Retirada"):
        return erro("Forma de entrega inválida.")
    if forma_pagamento not in ("pix", "cartao_entrega", "dinheiro"):
        return erro("Forma de pagamento inválida.")
    if forma_entrega == "Delivery" and (not endereco or endereco.startswith("N/A")):
        return erro("Informe o endereço de entrega.")

    try:
        itens = montar_itens(itens_payload)
        subtotal_calculado = round(sum(item.preco * item.quantidade for item in itens), 2)
        taxa_informada = round(float(data.get("taxaEntrega") or data.get("taxa_entrega") or 0), 2)
        taxa_entrega = max(0.0, taxa_informada) if forma_entrega == "Delivery" else 0.0
        total_calculado = round(subtotal_calculado + taxa_entrega, 2)
        subtotal = subtotal_calculado
        total = total_calculado
    except (TypeError, ValueError) as exc:
        return erro(str(exc) if str(exc) else "Dados do pedido inválidos.")

    if total <= 0:
        return erro("O total do pedido deve ser maior que zero.")

    pedido = Pedido(
        nome=nome,
        whatsapp=whatsapp,
        whatsapp_digits=digits,
        forma_entrega=forma_entrega,
        endereco=endereco if forma_entrega == "Delivery" else None,
        observacao=observacao or None,
        forma_pagamento=forma_pagamento,
        troco=troco if forma_pagamento == "dinheiro" else None,
        subtotal=subtotal,
        taxa_entrega=taxa_entrega if forma_entrega == "Delivery" else 0,
        total=total,
        status=STATUS_AGUARDANDO_PAGAMENTO if forma_pagamento == "pix" else STATUS_AGUARDANDO_APROVACAO,
        pago=False,
        itens=itens,
    )
    db.session.add(pedido)
    db.session.flush()

    resposta = {"pedido": pedido.to_dict()}

    if forma_pagamento == "pix":
        checkout, falha = criar_checkout_infinitepay(nome, total)
        if falha:
            db.session.rollback()
            return falha
        pedido.order_nsu = checkout["order_nsu"]
        if checkout.get("invoice_slug"):
            pedido.invoice_slug = checkout["invoice_slug"]
        db.session.commit()
        resposta["pedido"] = pedido.to_dict()
        resposta["checkout_url"] = checkout["checkout_url"]
        resposta["order_nsu"] = checkout["order_nsu"]
        return jsonify(resposta)

    db.session.commit()
    resposta["pedido"] = pedido.to_dict()
    return jsonify(resposta), 201


@app.post("/api/pedidos/acompanhar")
def acompanhar_pedido():
    expirar_pedidos_pendentes_antigos()
    data = request.get_json(silent=True) or {}
    tipo = str(data.get("tipo") or "").strip().lower()
    consulta = str(data.get("consulta") or data.get("q") or "").strip()
    digits = somente_digitos(consulta)

    if not consulta:
        return erro("Informe o WhatsApp ou o Nome para acompanhar o pedido.")

    filtros = []

    if tipo == "nome":
        if len(consulta) < 2:
            return erro("Informe pelo menos 2 caracteres do nome para buscar.")
        filtros.append(func.lower(func.trim(Pedido.nome)) == consulta.lower())
    elif tipo == "whatsapp":
        if not digits or len(digits) < 8:
            return erro("Informe um número de WhatsApp válido (mínimo 8 dígitos).")
        termo_whatsapp = digits[-11:] if len(digits) >= 11 else digits
        filtros.append(Pedido.whatsapp_digits.contains(termo_whatsapp))
    else:
        # Fallback genérico se o tipo não for especificado
        if digits and len(digits) >= 8:
            termo_whatsapp = digits[-11:] if len(digits) >= 11 else digits
            filtros.append(Pedido.whatsapp_digits.contains(termo_whatsapp))
        if len(consulta) >= 2:
            filtros.append(func.lower(func.trim(Pedido.nome)) == consulta.lower())

    if not filtros:
        return erro("Informe um WhatsApp válido ou o seu nome.")

    pedidos = (
        Pedido.query.filter(or_(*filtros))
        .order_by(Pedido.criado_em.desc())
        .limit(8)
        .all()
    )
    return jsonify({"pedidos": [pedido.to_dict() for pedido in pedidos]})


@app.post("/api/verificar-pix")
def verificar_pix():
    expirar_pedidos_pendentes_antigos()
    data = request.get_json(silent=True) or {}
    order_nsu = str(data.get("order_nsu") or "").strip()
    transaction_nsu = str(data.get("transaction_nsu") or "").strip()
    slug = str(data.get("slug") or data.get("invoice_slug") or "").strip()
    if not order_nsu or not transaction_nsu or not slug:
        return erro("Dados de confirmação incompletos.")

    pedido = Pedido.query.filter_by(order_nsu=order_nsu).first()
    registrar_metadados_infinitepay(pedido, transaction_nsu=transaction_nsu, invoice_slug=slug)

    if pedido and pedido.pago:
        return jsonify(
            {
                "paid": True,
                "capture_method": pedido.captura_pagamento or "pix",
                "pedido": pedido.to_dict(),
            }
        )

    pagamento, falha = consultar_pagamento_infinitepay(order_nsu, transaction_nsu, slug)
    if falha:
        return falha

    if pagamento["paid"] and pedido:
        ativar_pedido_pago(pedido, pagamento.get("capture_method"))

    return jsonify(
        {
            "paid": pagamento["paid"],
            "capture_method": pagamento.get("capture_method"),
            "pedido": pedido.to_dict() if pedido and pagamento["paid"] else None,
        }
    )


@app.post("/api/webhooks/infinitepay")
def webhook_infinitepay():
    payload = request.get_json(silent=True) or {}
    order_nsu = str(payload.get("order_nsu") or "").strip()
    transaction_nsu = str(payload.get("transaction_nsu") or "").strip()
    invoice_slug = str(payload.get("invoice_slug") or payload.get("slug") or "").strip()

    if not order_nsu or not transaction_nsu:
        return erro("Payload de webhook incompleto.", 400)

    pedido = Pedido.query.filter_by(order_nsu=order_nsu).first()
    if not pedido:
        print(f"Webhook InfinitePay ignorado: pedido não encontrado para order_nsu={order_nsu}.")
        return {"status": "ok"}

    # Salva transaction_nsu e invoice_slug antes da consulta para permitir revalidação (polling)
    registrar_metadados_infinitepay(pedido, transaction_nsu=transaction_nsu, invoice_slug=invoice_slug)

    if pedido.pago:
        return {"status": "ok"}

    slug_consulta = invoice_slug or pedido.invoice_slug
    if not slug_consulta:
        print(f"Webhook InfinitePay sem invoice_slug para pedido {order_nsu}.")
        return erro("invoice_slug ausente no webhook.", 400)

    # Consulta a API da InfinitePay para validar autenticidade do pagamento
    pagamento, falha = consultar_pagamento_infinitepay(order_nsu, transaction_nsu, slug_consulta)
    if falha:
        print(f"Webhook InfinitePay: falha ao consultar API para {order_nsu}.")
        return erro("Não foi possível validar o pagamento na InfinitePay.", 502)

    if pagamento and pagamento.get("paid"):
        ativar_pedido_pago(pedido, pagamento.get("capture_method") or payload.get("capture_method") or "pix")
        print(f"Pagamento InfinitePay autenticado e confirmado para o pedido {order_nsu}.")
        return {"status": "ok"}

    print(f"Webhook InfinitePay recebido mas pagamento ainda não consta como pago na API: {order_nsu}")
    return erro("Pagamento ainda não confirmado na InfinitePay.", 400)


@app.get("/api/admin/pedidos")
@login_admin_obrigatorio
def admin_listar_pedidos():
    expirar_pedidos_pendentes_antigos()
    revalidar_pagamentos_pendentes(cooldown_segundos=20)
    pedidos = (
        Pedido.query.filter(Pedido.status.in_(STATUS_KANBAN))
        .order_by(Pedido.criado_em.asc())
        .all()
    )
    colunas = {status: [] for status in STATUS_KANBAN}
    for pedido in pedidos:
        colunas[pedido.status].append(pedido.to_dict())
    return jsonify({"colunas": colunas})


@app.get("/api/admin/pedidos/todos")
@login_admin_obrigatorio
def admin_listar_todos_pedidos():
    expirar_pedidos_pendentes_antigos()
    revalidar_pagamentos_pendentes()
    pedidos = Pedido.query.order_by(Pedido.criado_em.desc()).all()
    return jsonify({"pedidos": [pedido.to_dict() for pedido in pedidos]})


@app.get("/api/admin/dashboard")
@login_admin_obrigatorio
@cache.cached(timeout=60)  # Cache de 1 minuto
def admin_dashboard():
    """Retorna estatísticas do comércio para o dashboard administrativo"""
    fuso_br = timezone(timedelta(hours=-3))
    agora_br = agora_utc().astimezone(fuso_br)
    inicio_hoje = agora_br.replace(hour=0, minute=0, second=0, microsecond=0)
    inicio_semana = inicio_hoje - timedelta(days=agora_br.weekday())
    inicio_mes = agora_br.replace(day=1, hour=0, minute=0, second=0, microsecond=0)

    # Converter para UTC para consultas no banco
    inicio_hoje_utc = inicio_hoje.astimezone(timezone.utc)
    inicio_semana_utc = inicio_semana.astimezone(timezone.utc)
    inicio_mes_utc = inicio_mes.astimezone(timezone.utc)

    # Status que representam vendas efetivas (não cancelados/expirados/aguardando)
    status_venda = [
        STATUS_AGUARDANDO_APROVACAO, "em_preparacao",
        "pronto_para_retirada", "saiu_para_entrega", "finalizado",
    ]

    def stats_periodo(inicio_utc):
        pedidos = Pedido.query.filter(
            Pedido.criado_em >= inicio_utc,
            Pedido.status.in_(status_venda),
        ).all()
        total_vendas = round(sum(p.total for p in pedidos), 2)
        total_pedidos = len(pedidos)
        ticket_medio = round(total_vendas / total_pedidos, 2) if total_pedidos else 0
        total_taxas_entrega = round(sum(float(p.taxa_entrega or 0) for p in pedidos if p.forma_entrega == "Delivery"), 2)
        valor_delivery = round(sum(p.total for p in pedidos if p.forma_entrega == "Delivery"), 2)
        valor_retirada = round(sum(p.total for p in pedidos if p.forma_entrega != "Delivery"), 2)
        delivery = sum(1 for p in pedidos if p.forma_entrega == "Delivery")
        retirada = total_pedidos - delivery
        pix = sum(1 for p in pedidos if "pix" in (p.forma_pagamento or "").lower())
        dinheiro = sum(1 for p in pedidos if p.forma_pagamento == "dinheiro")
        cartao = sum(1 for p in pedidos if "cartao" in (p.forma_pagamento or "").lower())
        return {
            "total_vendas": total_vendas,
            "total_pedidos": total_pedidos,
            "ticket_medio": ticket_medio,
            "total_taxas_entrega": total_taxas_entrega,
            "valor_delivery": valor_delivery,
            "valor_retirada": valor_retirada,
            "delivery": delivery,
            "retirada": retirada,
            "pix": pix,
            "dinheiro": dinheiro,
            "cartao": cartao,
        }

    hoje = stats_periodo(inicio_hoje_utc)
    semana = stats_periodo(inicio_semana_utc)
    mes = stats_periodo(inicio_mes_utc)

    # Vendas dos últimos 7 dias (para gráfico)
    vendas_por_dia = []
    for i in range(6, -1, -1):
        dia = inicio_hoje - timedelta(days=i)
        dia_seguinte = dia + timedelta(days=1)
        dia_utc = dia.astimezone(timezone.utc)
        dia_seguinte_utc = dia_seguinte.astimezone(timezone.utc)
        pedidos_dia = Pedido.query.filter(
            Pedido.criado_em >= dia_utc,
            Pedido.criado_em < dia_seguinte_utc,
            Pedido.status.in_(status_venda),
        ).all()
        vendas_por_dia.append({
            "data": dia.strftime("%d/%m"),
            "dia_semana": ["Seg", "Ter", "Qua", "Qui", "Sex", "Sáb", "Dom"][dia.weekday()],
            "total": round(sum(p.total for p in pedidos_dia), 2),
            "pedidos": len(pedidos_dia),
        })

    # Pedidos recentes (últimos 5 finalizados)
    recentes = Pedido.query.filter(
        Pedido.status == "finalizado"
    ).order_by(Pedido.atualizado_em.desc()).limit(5).all()

    # Totais gerais (all time)
    total_geral = Pedido.query.filter(Pedido.status.in_(status_venda)).count()
    receita_geral = db.session.query(
        func.coalesce(func.sum(Pedido.total), 0)
    ).filter(Pedido.status.in_(status_venda)).scalar()
    total_taxas_geral = db.session.query(
        func.coalesce(func.sum(Pedido.taxa_entrega), 0)
    ).filter(Pedido.status.in_(status_venda), Pedido.forma_entrega == "Delivery").scalar()
    total_retirada_geral = db.session.query(
        func.coalesce(func.sum(Pedido.total), 0)
    ).filter(Pedido.status.in_(status_venda), Pedido.forma_entrega != "Delivery").scalar()
    total_delivery_geral = db.session.query(
        func.coalesce(func.sum(Pedido.total), 0)
    ).filter(Pedido.status.in_(status_venda), Pedido.forma_entrega == "Delivery").scalar()

    # Pedidos cancelados hoje
    cancelados_hoje = Pedido.query.filter(
        Pedido.criado_em >= inicio_hoje_utc,
        Pedido.status.in_([STATUS_CANCELADO, STATUS_EXPIRADO]),
    ).count()

    return jsonify({
        "hoje": hoje,
        "semana": semana,
        "mes": mes,
        "vendas_por_dia": vendas_por_dia,
        "recentes": [p.to_dict(incluir_itens=False) for p in recentes],
        "totais": {
            "pedidos": total_geral,
            "receita": round(float(receita_geral), 2),
            "taxas_entrega": round(float(total_taxas_geral), 2),
            "valor_retirada": round(float(total_retirada_geral), 2),
            "valor_delivery": round(float(total_delivery_geral), 2),
        },
        "cancelados_hoje": cancelados_hoje,
        "hora_servidor": agora_br.strftime("%H:%M"),
    })


@app.get("/api/admin/dashboard/clientes")
@login_admin_obrigatorio
def admin_dashboard_clientes():
    """Retorna os clientes com mais pedidos válidos, com filtros de nome ou WhatsApp."""
    busca = str(request.args.get("busca") or "").strip()[:120]
    tipo_filtro = str(request.args.get("tipo") or "todos").strip().lower()
    if tipo_filtro not in {"todos", "nome", "telefone"}:
        return erro("Tipo de filtro inválido.")

    status_venda = [
        STATUS_AGUARDANDO_APROVACAO, "em_preparacao",
        "pronto_para_retirada", "saiu_para_entrega", "finalizado",
    ]

    consulta = db.session.query(
        Pedido.whatsapp_digits.label("whatsapp_digits"),
        func.max(Pedido.nome).label("nome"),
        func.max(Pedido.whatsapp).label("whatsapp"),
        func.count(Pedido.id).label("pedidos"),
        func.coalesce(func.sum(Pedido.total), 0).label("total_gasto"),
        func.max(Pedido.criado_em).label("ultimo_pedido"),
    ).filter(Pedido.status.in_(status_venda))

    if busca:
        busca_nome = busca.lower()
        busca_telefone = somente_digitos(busca)
        if tipo_filtro == "nome":
            consulta = consulta.filter(func.lower(Pedido.nome).contains(busca_nome))
        elif tipo_filtro == "telefone":
            if not busca_telefone:
                return jsonify({"clientes": []})
            consulta = consulta.filter(Pedido.whatsapp_digits.contains(busca_telefone))
        else:
            filtros = [func.lower(Pedido.nome).contains(busca_nome)]
            if busca_telefone:
                filtros.append(Pedido.whatsapp_digits.contains(busca_telefone))
            consulta = consulta.filter(or_(*filtros))

    clientes = (
        consulta.group_by(Pedido.whatsapp_digits)
        .order_by(
            func.count(Pedido.id).desc(),
            func.sum(Pedido.total).desc(),
            func.max(Pedido.criado_em).desc(),
        )
        .limit(10)
        .all()
    )

    return jsonify({
        "clientes": [
            {
                "nome": cliente.nome or "Cliente não informado",
                "whatsapp": cliente.whatsapp or cliente.whatsapp_digits,
                "pedidos": int(cliente.pedidos or 0),
                "total_gasto": round(float(cliente.total_gasto or 0), 2),
                "ticket_medio": round(float(cliente.total_gasto or 0) / cliente.pedidos, 2) if cliente.pedidos else 0,
                "ultimo_pedido": format_iso_utc(cliente.ultimo_pedido),
            }
            for cliente in clientes
        ],
    })


@app.get("/api/admin/dashboard/dia")
@login_admin_obrigatorio
def admin_dashboard_dia():
    """Retorna estatísticas de vendas de um dia específico (YYYY-MM-DD)"""
    data_param = request.args.get("data", "").strip()
    if not data_param:
        return erro("Informe a data no formato YYYY-MM-DD.")

    try:
        data_dt = datetime.strptime(data_param, "%Y-%m-%d")
    except ValueError:
        return erro("Data inválida. Use o formato YYYY-MM-DD.")

    fuso_br = timezone(timedelta(hours=-3))
    inicio_dia = data_dt.replace(hour=0, minute=0, second=0, microsecond=0, tzinfo=fuso_br)
    fim_dia = inicio_dia + timedelta(days=1)
    inicio_dia_utc = inicio_dia.astimezone(timezone.utc)
    fim_dia_utc = fim_dia.astimezone(timezone.utc)

    status_venda = [
        STATUS_AGUARDANDO_APROVACAO, "em_preparacao",
        "pronto_para_retirada", "saiu_para_entrega", "finalizado",
    ]

    pedidos = (
        Pedido.query.filter(
            Pedido.criado_em >= inicio_dia_utc,
            Pedido.criado_em < fim_dia_utc,
            Pedido.status.in_(status_venda),
        )
        .order_by(Pedido.criado_em.desc())
        .all()
    )

    total_vendas = round(sum(p.total for p in pedidos), 2)
    total_pedidos = len(pedidos)
    ticket_medio = round(total_vendas / total_pedidos, 2) if total_pedidos else 0
    total_taxas = round(sum(float(p.taxa_entrega or 0) for p in pedidos if p.forma_entrega == "Delivery"), 2)
    valor_delivery = round(sum(p.total for p in pedidos if p.forma_entrega == "Delivery"), 2)
    valor_retirada = round(sum(p.total for p in pedidos if p.forma_entrega != "Delivery"), 2)
    delivery = sum(1 for p in pedidos if p.forma_entrega == "Delivery")
    retirada = total_pedidos - delivery
    pix = sum(1 for p in pedidos if "pix" in (p.forma_pagamento or "").lower())
    dinheiro = sum(1 for p in pedidos if p.forma_pagamento == "dinheiro")
    cartao = sum(1 for p in pedidos if "cartao" in (p.forma_pagamento or "").lower())

    cancelados = Pedido.query.filter(
        Pedido.criado_em >= inicio_dia_utc,
        Pedido.criado_em < fim_dia_utc,
        Pedido.status.in_([STATUS_CANCELADO, STATUS_EXPIRADO]),
    ).count()

    nomes_dias = ["Segunda-feira", "Terça-feira", "Quarta-feira", "Quinta-feira", "Sexta-feira", "Sábado", "Domingo"]
    dia_semana = nomes_dias[data_dt.weekday()]

    return jsonify({
        "data": data_param,
        "data_formatada": data_dt.strftime("%d/%m/%Y"),
        "dia_semana": dia_semana,
        "total_vendas": total_vendas,
        "total_pedidos": total_pedidos,
        "ticket_medio": ticket_medio,
        "total_taxas_entrega": total_taxas,
        "valor_delivery": valor_delivery,
        "valor_retirada": valor_retirada,
        "delivery": delivery,
        "retirada": retirada,
        "pix": pix,
        "dinheiro": dinheiro,
        "cartao": cartao,
        "cancelados": cancelados,
        "pedidos": [p.to_dict() for p in pedidos],
    })

@app.get("/api/admin/dashboard/mes")
@login_admin_obrigatorio
def admin_dashboard_mes():
    """Retorna estatísticas diárias de um mês completo para o calendário"""
    try:
        ano = int(request.args.get("ano", 0))
        mes = int(request.args.get("mes", 0))
        if not (1 <= mes <= 12 and ano >= 2000):
            raise ValueError()
    except (ValueError, TypeError):
        return erro("Informe ano e mês válidos (ex: ano=2026&mes=10).")

    fuso_br = timezone(timedelta(hours=-3))

    # Calcular último dia do mês sem importar calendar
    if mes == 12:
        primeiro_proximo = datetime(ano + 1, 1, 1)
    else:
        primeiro_proximo = datetime(ano, mes + 1, 1)
    ultimo_dia = (primeiro_proximo - timedelta(days=1)).day

    status_venda = [
        STATUS_AGUARDANDO_APROVACAO, "em_preparacao",
        "pronto_para_retirada", "saiu_para_entrega", "finalizado",
    ]

    # Buscar todos os pedidos do mês em uma única query
    inicio_mes = datetime(ano, mes, 1, 0, 0, 0, tzinfo=fuso_br).astimezone(timezone.utc)
    fim_mes = primeiro_proximo.replace(tzinfo=fuso_br).astimezone(timezone.utc)

    pedidos_mes = Pedido.query.filter(
        Pedido.criado_em >= inicio_mes,
        Pedido.criado_em < fim_mes,
    ).all()

    # Indexar pedidos por dia (BR)
    from collections import defaultdict
    pedidos_por_dia = defaultdict(list)
    cancelados_por_dia = defaultdict(int)
    for p in pedidos_mes:
        criado_br = p.criado_em.replace(tzinfo=timezone.utc).astimezone(fuso_br) if p.criado_em.tzinfo is None else p.criado_em.astimezone(fuso_br)
        dia_num = criado_br.day
        if p.status in [STATUS_CANCELADO, STATUS_EXPIRADO]:
            cancelados_por_dia[dia_num] += 1
        elif p.status in status_venda:
            pedidos_por_dia[dia_num].append(p)

    dias = []
    max_vendas = 0.0
    for dia_num in range(1, ultimo_dia + 1):
        pedidos_dia = pedidos_por_dia[dia_num]
        total_vendas = round(sum(p.total for p in pedidos_dia), 2)
        total_pedidos = len(pedidos_dia)
        ticket_medio = round(total_vendas / total_pedidos, 2) if total_pedidos else 0
        delivery = sum(1 for p in pedidos_dia if p.forma_entrega == "Delivery")
        if total_vendas > max_vendas:
            max_vendas = total_vendas

        data_dt = datetime(ano, mes, dia_num)
        nomes_dias = ["Segunda-feira", "Terça-feira", "Quarta-feira", "Quinta-feira", "Sexta-feira", "Sábado", "Domingo"]
        dias.append({
            "dia": dia_num,
            "data": f"{ano:04d}-{mes:02d}-{dia_num:02d}",
            "data_formatada": data_dt.strftime("%d/%m/%Y"),
            "dia_semana": nomes_dias[data_dt.weekday()],
            "total_vendas": total_vendas,
            "total_pedidos": total_pedidos,
            "ticket_medio": ticket_medio,
            "delivery": delivery,
            "retirada": total_pedidos - delivery,
            "cancelados": cancelados_por_dia[dia_num],
        })

    nomes_meses = ["Janeiro", "Fevereiro", "Março", "Abril", "Maio", "Junho",
                   "Julho", "Agosto", "Setembro", "Outubro", "Novembro", "Dezembro"]

    return jsonify({
        "ano": ano,
        "mes": mes,
        "nome_mes": nomes_meses[mes - 1],
        "total_dias": ultimo_dia,
        "dias": dias,
        "max_vendas": round(max_vendas, 2),
    })

@app.get("/api/admin/configuracoes/horario-funcionamento")
@login_admin_obrigatorio
def obter_config_horario():
    """Retorna o estado atual do horário de funcionamento (ativo = aberto, desativado = fechado)"""
    aberto, msg = restaurante_aberto()
    return jsonify({
        "ativo": aberto,
        "aberto": aberto,
        "ignorar_horario_funcionamento": aberto,
        "mensagem": msg
    })

@app.post("/api/admin/configuracoes/horario-funcionamento")
@login_admin_obrigatorio
def atualizar_config_horario():
    """Ativa ou desativa o recebimento de pedidos no restaurante"""
    data = request.get_json(silent=True) or {}
    if "ativo" in data:
        ativo = bool(data.get("ativo"))
    elif "ignorar" in data:
        ativo = bool(data.get("ignorar"))
    elif "aberto" in data:
        ativo = bool(data.get("aberto"))
    else:
        ativo = True

    Configuracao.set("horario_funcionamento_ativo", "true" if ativo else "false")
    Configuracao.set("ignorar_horario_funcionamento", "true" if ativo else "false")

    # Limpar cache quando status mudar
    cache.delete_memoized(status_loja)

    mensagem = (
        "Horário de funcionamento ativado. Restaurante aberto para receber pedidos!"
        if ativo
        else "Horário de funcionamento desativado. Restaurante fechado para novos pedidos."
    )

    return jsonify({
        "success": True,
        "ativo": ativo,
        "aberto": ativo,
        "ignorar_horario_funcionamento": ativo,
        "mensagem": mensagem
    })

@app.patch("/api/admin/pedidos/<int:pedido_id>/status")
@login_admin_obrigatorio
def admin_atualizar_status(pedido_id):
    data = request.get_json(silent=True) or {}
    novo_status = str(data.get("status") or "").strip()
    if novo_status not in STATUS_KANBAN:
        return erro("Status inválido.")

    pedido = Pedido.query.get_or_404(pedido_id)
    if pedido.status not in STATUS_KANBAN and pedido.status != STATUS_AGUARDANDO_PAGAMENTO:
        return erro("Este pedido não pode ser movido no quadro.")
    if pedido.status == STATUS_AGUARDANDO_PAGAMENTO:
        return erro("Este pedido ainda está aguardando pagamento.")

    pedido.status = novo_status
    pedido.atualizado_em = agora_utc()
    db.session.commit()
    return jsonify({"pedido": pedido.to_dict()})


@app.post("/api/admin/pedidos/<int:pedido_id>/revalidar-pix")
@login_admin_obrigatorio
def admin_revalidar_pix(pedido_id):
    pedido = Pedido.query.get_or_404(pedido_id)
    if pedido.pago:
        return jsonify({
            "paid": True,
            "mensagem": "Este pedido já está marcado como pago.",
            "pedido": pedido.to_dict(),
        })

    if not pedido.order_nsu or not pedido.transaction_nsu or not pedido.invoice_slug:
        return erro(
            "A InfinitePay ainda não enviou os identificadores da transação para este pedido. "
            "Se você já confirmou o PIX na conta, utilize a opção 'Confirmar PIX Manualmente'.",
            409,
        )

    pagamento, falha = consultar_pagamento_infinitepay(
        pedido.order_nsu, pedido.transaction_nsu, pedido.invoice_slug
    )
    if falha:
        return falha

    if pagamento and pagamento.get("paid"):
        ativar_pedido_pago(pedido, pagamento.get("capture_method") or "pix")
        return jsonify({
            "paid": True,
            "mensagem": "Pagamento confirmado pela InfinitePay! Pedido enviado para Aguardando aprovação.",
            "pedido": pedido.to_dict(),
        })

    return jsonify({
        "paid": False,
        "mensagem": "A InfinitePay informou que este pagamento ainda não foi concluído.",
        "pedido": pedido.to_dict(),
    })


@app.post("/api/admin/pedidos/<int:pedido_id>/confirmar-pix")
@login_admin_obrigatorio
def admin_confirmar_pix_manual(pedido_id):
    pedido = Pedido.query.get_or_404(pedido_id)
    if pedido.pago and pedido.status in STATUS_KANBAN:
        return jsonify({
            "mensagem": "Este pedido já estava confirmado.",
            "pedido": pedido.to_dict(),
        })

    if "pix" not in (pedido.forma_pagamento or "").lower():
        return erro("A confirmação manual é exclusiva para pedidos via PIX.", 400)

    ativar_pedido_pago(pedido, "pix")
    return jsonify({
        "mensagem": "Pagamento PIX confirmado manualmente! Pedido enviado para Aguardando aprovação.",
        "pedido": pedido.to_dict(),
    })


if __name__ == "__main__":
    app.run(debug=True, port=5000)
