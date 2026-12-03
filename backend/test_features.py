import sys
import os
import tempfile
from pathlib import Path
from datetime import datetime, timezone, timedelta

_TEMP_DIR = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
os.environ["DATABASE_URL"] = "sqlite:///" + (Path(_TEMP_DIR.name) / "test_features.db").as_posix()

sys.path.insert(0, str(Path(__file__).resolve().parent))
from app import app, db, restaurante_aberto, expirar_pedidos_pendentes_antigos
from models import Pedido, STATUS_AGUARDANDO_PAGAMENTO, STATUS_EXPIRADO, Configuracao

def test_schedules():
    with app.app_context():
        Configuracao.set("horario_funcionamento_ativo", "false")
        aberto_desativado, msg = restaurante_aberto()
        assert not aberto_desativado, f"Deveria estar fechado quando desativado, obtido: {aberto_desativado}"
        assert "fechado" in msg.lower()

        Configuracao.set("horario_funcionamento_ativo", "true")
        aberto_ativado, _ = restaurante_aberto()
        assert aberto_ativado, f"Deveria estar aberto quando ativado, obtido: {aberto_ativado}"

        print("✓ Testes de status de funcionamento passaram com sucesso!")

def test_expiration():
    with app.app_context():
        agora = datetime.now(timezone.utc)
        p1 = Pedido(
            nome="Teste Expirar", whatsapp="(31) 99999-9999", whatsapp_digits="31999999999",
            forma_entrega="Retirada", forma_pagamento="pix", subtotal=30.0, total=30.0,
            status=STATUS_AGUARDANDO_PAGAMENTO, pago=False,
            criado_em=agora - timedelta(minutes=70)
        )
        p2 = Pedido(
            nome="Teste Recente", whatsapp="(31) 99999-9999", whatsapp_digits="31999999999",
            forma_entrega="Retirada", forma_pagamento="pix", subtotal=30.0, total=30.0,
            status=STATUS_AGUARDANDO_PAGAMENTO, pago=False,
            criado_em=agora - timedelta(minutes=10)
        )
        db.session.add_all([p1, p2])
        db.session.commit()

        expirar_pedidos_pendentes_antigos(minutos=60)
        db.session.refresh(p1)
        db.session.refresh(p2)
        assert p1.status == STATUS_EXPIRADO, f"p1 deveria ser expirado mas é {p1.status}"
        assert p2.status == STATUS_AGUARDANDO_PAGAMENTO, f"p2 deveria ser aguardando_pagamento mas é {p2.status}"
        print("✓ Teste de expiração de pedidos PIX antigos passou com sucesso!")

        db.session.delete(p1)
        db.session.delete(p2)
        db.session.commit()

def test_adicionais():
    with app.app_context():
        from app import calcular_preco_unitario_item, PRECO_BASE_COMBO
        preco = calcular_preco_unitario_item("Combo Hambúrguer Artesanal", "1x Blend 120g, 2x Ovo Extra")
        esperado = PRECO_BASE_COMBO + 10.00 + (2 * 4.00)
        assert preco == round(esperado, 2), f"Preço incorreto: {preco} vs {esperado}"
        print("✓ Teste de cálculo de adicionais (incluindo Blend 120g) passou com sucesso!")

def test_dashboard():
    with app.app_context():
        # Cria um cliente de teste autenticado
        with app.test_client() as client:
            with client.session_transaction() as sess:
                sess["admin"] = True
            
            # Insere pedidos de delivery e retirada para teste
            agora = datetime.now(timezone.utc)
            p_del = Pedido(
                nome="Cliente Delivery", whatsapp="(31) 99999-1111", whatsapp_digits="31999991111",
                forma_entrega="Delivery", forma_pagamento="pix", subtotal=50.0, taxa_entrega=7.0, total=57.0,
                status="finalizado", pago=True, criado_em=agora
            )
            p_ret = Pedido(
                nome="Cliente Retirada", whatsapp="(31) 99999-2222", whatsapp_digits="31999992222",
                forma_entrega="Retirada", forma_pagamento="dinheiro", subtotal=40.0, taxa_entrega=0.0, total=40.0,
                status="finalizado", pago=True, criado_em=agora
            )
            db.session.add_all([p_del, p_ret])
            db.session.commit()

            res = client.get("/api/admin/dashboard")
            assert res.status_code == 200, f"Status code inesperado: {res.status_code}"
            data = res.get_json()

            assert "total_taxas_entrega" in data["hoje"], "total_taxas_entrega faltando em hoje"
            assert "valor_delivery" in data["hoje"], "valor_delivery faltando em hoje"
            assert "valor_retirada" in data["hoje"], "valor_retirada faltando em hoje"
            assert data["hoje"]["total_taxas_entrega"] >= 7.0, f"Taxas hoje esperadas >= 7.0, obtido: {data['hoje']['total_taxas_entrega']}"
            assert data["hoje"]["valor_delivery"] >= 57.0, f"Valor delivery hoje obtido: {data['hoje']['valor_delivery']}"
            assert data["hoje"]["valor_retirada"] >= 40.0, f"Valor retirada hoje obtido: {data['hoje']['valor_retirada']}"

            assert "taxas_entrega" in data["totais"], "taxas_entrega faltando em totais"
            assert "valor_delivery" in data["totais"], "valor_delivery faltando em totais"
            assert "valor_retirada" in data["totais"], "valor_retirada faltando em totais"

            # Limpa
            db.session.delete(p_del)
            db.session.delete(p_ret)
            db.session.commit()
            print("✓ Teste de métricas de taxas de entrega e retirada no Dashboard passou com sucesso!")



def test_dashboard_clientes_mais_pedidos():
    with app.app_context():
        with app.test_client() as client:
            with client.session_transaction() as sess:
                sess["admin"] = True

            telefones_teste = ["31988880001", "31988880002"]
            Pedido.query.filter(Pedido.whatsapp_digits.in_(telefones_teste)).delete(synchronize_session=False)
            db.session.commit()

            agora = datetime.now(timezone.utc)
            pedidos = [
                Pedido(
                    nome="Cliente Ranking Principal", whatsapp="(31) 98888-0001", whatsapp_digits="31988880001",
                    forma_entrega="Delivery", forma_pagamento="pix", subtotal=30.0, total=30.0,
                    status="finalizado", pago=True, criado_em=agora - timedelta(days=2),
                ),
                Pedido(
                    nome="Cliente Ranking Principal", whatsapp="(31) 98888-0001", whatsapp_digits="31988880001",
                    forma_entrega="Retirada", forma_pagamento="dinheiro", subtotal=45.0, total=45.0,
                    status="finalizado", pago=True, criado_em=agora - timedelta(days=1),
                ),
                Pedido(
                    nome="Cliente Ranking Secundario", whatsapp="(31) 98888-0002", whatsapp_digits="31988880002",
                    forma_entrega="Retirada", forma_pagamento="pix", subtotal=50.0, total=50.0,
                    status="finalizado", pago=True, criado_em=agora,
                ),
            ]
            db.session.add_all(pedidos)
            db.session.commit()

            try:
                resposta_nome = client.get(
                    "/api/admin/dashboard/clientes?tipo=nome&busca=Cliente%20Ranking"
                )
                assert resposta_nome.status_code == 200
                clientes_nome = resposta_nome.get_json()["clientes"]
                assert clientes_nome[0]["nome"] == "Cliente Ranking Principal"
                assert clientes_nome[0]["pedidos"] == 2
                assert clientes_nome[0]["total_gasto"] == 75.0
                assert clientes_nome[0]["ticket_medio"] == 37.5

                resposta_telefone = client.get(
                    "/api/admin/dashboard/clientes?tipo=telefone&busca=(31)%2098888-0002"
                )
                assert resposta_telefone.status_code == 200
                clientes_telefone = resposta_telefone.get_json()["clientes"]
                assert len(clientes_telefone) == 1
                assert clientes_telefone[0]["nome"] == "Cliente Ranking Secundario"
                assert clientes_telefone[0]["pedidos"] == 1
            finally:
                for pedido in pedidos:
                    db.session.delete(pedido)
                db.session.commit()

            print("✓ Teste do ranking de clientes e filtros por nome/telefone passou com sucesso!")

if __name__ == "__main__":
    try:
        test_schedules()
        test_expiration()
        test_adicionais()
        test_dashboard()
        test_dashboard_clientes_mais_pedidos()
        print("TODOS OS TESTES PASSARAM COM SUCESSO!")
    finally:
        with app.app_context():
            db.session.remove()
            db.engine.dispose()
        _TEMP_DIR.cleanup()
