import os
import sys
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

BACKEND_DIR = Path(__file__).resolve().parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

# Isola o banco de dados dos testes em diretório temporário antes de importar app
_TEMP_DIR = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
os.environ["DATABASE_URL"] = "sqlite:///" + (Path(_TEMP_DIR.name) / "test_pix.db").as_posix()
os.environ["INFINITEPAY_HANDLE"] = "montaeburguer"
os.environ["FRONTEND_URL"] = "https://montae.example.com"
os.environ["PUBLIC_BACKEND_URL"] = "https://api.montae.example.com"

import app as app_module  # noqa: E402
from models import (  # noqa: E402
    STATUS_AGUARDANDO_APROVACAO,
    STATUS_AGUARDANDO_PAGAMENTO,
    STATUS_EXPIRADO,
    ItemPedido,
    Pedido,
    agora_utc,
    db,
)


class PixPaymentsTestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = app_module.app
        cls.app.config["TESTING"] = True

    @classmethod
    def tearDownClass(cls):
        with cls.app.app_context():
            db.session.remove()
            db.engine.dispose()
        _TEMP_DIR.cleanup()

    def setUp(self):
        with self.app.app_context():
            db.drop_all()
            db.create_all()
        app_module._ultima_revalidacao_em = None
        self.client = self.app.test_client()

    def _criar_pedido_pix(
        self,
        *,
        order_nsu="montae-test-123",
        transaction_nsu=None,
        invoice_slug=None,
        status=STATUS_AGUARDANDO_PAGAMENTO,
        pago=False,
        minutos_atras=0,
    ):
        with self.app.app_context():
            pedido = Pedido(
                nome="Cliente Teste PIX",
                whatsapp="(31) 99999-8888",
                whatsapp_digits="31999998888",
                forma_entrega="Delivery",
                endereco="Rua Teste, 100",
                forma_pagamento="pix",
                subtotal=39.90,
                taxa_entrega=5.00,
                total=44.90,
                status=status,
                pago=pago,
                order_nsu=order_nsu,
                transaction_nsu=transaction_nsu,
                invoice_slug=invoice_slug,
                criado_em=agora_utc() - timedelta(minutes=minutos_atras),
                itens=[
                    ItemPedido(
                        titulo="Combo Hambúrguer Artesanal",
                        quantidade=1,
                        preco=39.90,
                        pao="Brioche",
                        ponto="Ao ponto",
                        cebola="Sem cebola",
                        queijo="Cheddar",
                        molho_gratis="Maionese",
                    )
                ],
            )
            db.session.add(pedido)
            db.session.commit()
            return pedido.id

    def test_criar_pedido_pix_salva_aguardando_pagamento_e_slug_se_retornado(self):
        fake_checkout = {
            "checkout_url": "https://checkout.infinitepay.io/montaeburguer/inv-slug-001",
            "order_nsu": "montae-created-001",
            "invoice_slug": "inv-slug-001",
        }
        with patch.object(app_module, "criar_checkout_infinitepay", return_value=(fake_checkout, None)):
            resp = self.client.post(
                "/api/pedidos",
                json={
                    "nome": "Maria PIX",
                    "whatsapp": "(31) 99888-7766",
                    "forma_entrega": "Retirada",
                    "forma_pagamento": "pix",
                    "hamburgueres": [{"title": "Combo Hambúrguer Artesanal", "quantity": 1}],
                },
            )
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertEqual(data["pedido"]["status"], STATUS_AGUARDANDO_PAGAMENTO)
        self.assertFalse(data["pedido"]["pago"])

        with self.app.app_context():
            pedido = Pedido.query.filter_by(order_nsu="montae-created-001").first()
            self.assertIsNotNone(pedido)
            self.assertEqual(pedido.invoice_slug, "inv-slug-001")

    def test_webhook_usa_invoice_slug_em_vez_do_handle_e_aprova_pedido(self):
        pedido_id = self._criar_pedido_pix(order_nsu="montae-wh-1")
        chamadas = []

        def fake_consulta(order_nsu, transaction_nsu, slug):
            chamadas.append((order_nsu, transaction_nsu, slug))
            return {"paid": True, "capture_method": "pix"}, None

        with patch.object(app_module, "consultar_pagamento_infinitepay", side_effect=fake_consulta):
            resp = self.client.post(
                "/api/webhooks/infinitepay",
                json={
                    "order_nsu": "montae-wh-1",
                    "transaction_nsu": "tx-uuid-111",
                    "invoice_slug": "slug-real-fatura-999",
                    "capture_method": "pix",
                },
            )

        self.assertEqual(resp.status_code, 200)
        self.assertEqual(chamadas, [("montae-wh-1", "tx-uuid-111", "slug-real-fatura-999")])

        with self.app.app_context():
            pedido = db.session.get(Pedido, pedido_id)
            self.assertTrue(pedido.pago)
            self.assertEqual(pedido.status, STATUS_AGUARDANDO_APROVACAO)
            self.assertEqual(pedido.forma_pagamento, "PIX (PAGO E CONFIRMADO)")
            self.assertEqual(pedido.transaction_nsu, "tx-uuid-111")
            self.assertEqual(pedido.invoice_slug, "slug-real-fatura-999")

    def test_webhook_retorna_erro_para_retry_quando_api_falha_e_salva_metadados(self):
        pedido_id = self._criar_pedido_pix(order_nsu="montae-wh-fail")

        with self.app.app_context():
            erro_resp = (app_module.jsonify({"detail": "timeout"}), 502)

        with patch.object(app_module, "consultar_pagamento_infinitepay", return_value=(None, erro_resp)):
            resp = self.client.post(
                "/api/webhooks/infinitepay",
                json={
                    "order_nsu": "montae-wh-fail",
                    "transaction_nsu": "tx-uuid-222",
                    "invoice_slug": "slug-fatura-222",
                },
            )

        self.assertEqual(resp.status_code, 502)
        with self.app.app_context():
            pedido = db.session.get(Pedido, pedido_id)
            self.assertFalse(pedido.pago)
            self.assertEqual(pedido.transaction_nsu, "tx-uuid-222")
            self.assertEqual(pedido.invoice_slug, "slug-fatura-222")

    def test_webhook_nao_usa_handle_como_fallback_quando_falta_invoice_slug(self):
        self._criar_pedido_pix(order_nsu="montae-wh-noslug")
        with patch.object(app_module, "consultar_pagamento_infinitepay") as mock_consulta:
            resp = self.client.post(
                "/api/webhooks/infinitepay",
                json={
                    "order_nsu": "montae-wh-noslug",
                    "transaction_nsu": "tx-uuid-333",
                },
            )
        self.assertEqual(resp.status_code, 400)
        mock_consulta.assert_not_called()

    def test_polling_revalida_aguardando_e_expirado_usando_invoice_slug(self):
        id_aguardando = self._criar_pedido_pix(
            order_nsu="montae-poll-1",
            transaction_nsu="tx-poll-1",
            invoice_slug="slug-poll-1",
            status=STATUS_AGUARDANDO_PAGAMENTO,
            minutos_atras=10,
        )
        id_expirado = self._criar_pedido_pix(
            order_nsu="montae-poll-2",
            transaction_nsu="tx-poll-2",
            invoice_slug="slug-poll-2",
            status=STATUS_EXPIRADO,
            minutos_atras=90,
        )
        id_sem_slug = self._criar_pedido_pix(
            order_nsu="montae-poll-3",
            transaction_nsu="tx-poll-3",
            invoice_slug=None,
            status=STATUS_AGUARDANDO_PAGAMENTO,
            minutos_atras=10,
        )

        consultados = []

        def fake_consulta(order_nsu, transaction_nsu, slug):
            consultados.append((order_nsu, transaction_nsu, slug))
            return {"paid": True, "capture_method": "pix"}, None

        with self.app.app_context():
            with patch.object(app_module, "consultar_pagamento_infinitepay", side_effect=fake_consulta):
                app_module.revalidar_pagamentos_pendentes(minutos_min=1, minutos_max=1440)

        self.assertEqual(
            set(consultados),
            {
                ("montae-poll-1", "tx-poll-1", "slug-poll-1"),
                ("montae-poll-2", "tx-poll-2", "slug-poll-2"),
            },
        )

        with self.app.app_context():
            p1 = db.session.get(Pedido, id_aguardando)
            p2 = db.session.get(Pedido, id_expirado)
            p3 = db.session.get(Pedido, id_sem_slug)
            self.assertTrue(p1.pago)
            self.assertEqual(p1.status, STATUS_AGUARDANDO_APROVACAO)
            self.assertTrue(p2.pago)
            self.assertEqual(p2.status, STATUS_AGUARDANDO_APROVACAO)
            self.assertFalse(p3.pago)
            self.assertEqual(p3.status, STATUS_AGUARDANDO_PAGAMENTO)

    def test_verificar_pix_salva_metadados_antes_de_falha_e_aceita_invoice_slug(self):
        pedido_id = self._criar_pedido_pix(order_nsu="montae-ver-1")

        with self.app.app_context():
            erro_resp = (app_module.jsonify({"detail": "erro rede"}), 502)

        with patch.object(app_module, "consultar_pagamento_infinitepay", return_value=(None, erro_resp)):
            resp = self.client.post(
                "/api/verificar-pix",
                json={
                    "order_nsu": "montae-ver-1",
                    "transaction_nsu": "tx-ver-1",
                    "invoice_slug": "slug-ver-1",
                },
            )
        self.assertEqual(resp.status_code, 502)

        with self.app.app_context():
            pedido = db.session.get(Pedido, pedido_id)
            self.assertEqual(pedido.transaction_nsu, "tx-ver-1")
            self.assertEqual(pedido.invoice_slug, "slug-ver-1")
            self.assertFalse(pedido.pago)

        # Agora simula retorno bem-sucedido
        with patch.object(
            app_module,
            "consultar_pagamento_infinitepay",
            return_value=({"paid": True, "capture_method": "pix"}, None),
        ):
            resp_ok = self.client.post(
                "/api/verificar-pix",
                json={
                    "order_nsu": "montae-ver-1",
                    "transaction_nsu": "tx-ver-1",
                    "slug": "slug-ver-1",
                },
            )
        self.assertEqual(resp_ok.status_code, 200)
        self.assertTrue(resp_ok.get_json()["paid"])
        self.assertEqual(resp_ok.get_json()["pedido"]["status"], STATUS_AGUARDANDO_APROVACAO)

    def test_expiracao_marca_antigos_como_expirado(self):
        id_antigo = self._criar_pedido_pix(order_nsu="montae-exp-1", minutos_atras=70)
        id_recente = self._criar_pedido_pix(order_nsu="montae-exp-2", minutos_atras=15)

        with self.app.app_context():
            app_module.expirar_pedidos_pendentes_antigos(minutos=60)
            antigo = db.session.get(Pedido, id_antigo)
            recente = db.session.get(Pedido, id_recente)
            self.assertEqual(antigo.status, STATUS_EXPIRADO)
            self.assertEqual(recente.status, STATUS_AGUARDANDO_PAGAMENTO)

    def test_admin_revalidar_e_confirmar_pix_manual(self):
        id_com_dados = self._criar_pedido_pix(
            order_nsu="montae-adm-1",
            transaction_nsu="tx-adm-1",
            invoice_slug="slug-adm-1",
            status=STATUS_EXPIRADO,
            minutos_atras=95,
        )
        id_sem_dados = self._criar_pedido_pix(
            order_nsu="montae-adm-2",
            status=STATUS_EXPIRADO,
            minutos_atras=95,
        )

        # Sem sessão admin deve retornar 401
        resp_unauth = self.client.post(f"/api/admin/pedidos/{id_com_dados}/revalidar-pix")
        self.assertEqual(resp_unauth.status_code, 401)

        with self.client.session_transaction() as sess:
            sess["admin"] = True

        # Pedido com dados: consulta InfinitePay com invoice_slug e reativa
        with patch.object(
            app_module,
            "consultar_pagamento_infinitepay",
            return_value=({"paid": True, "capture_method": "pix"}, None),
        ) as mock_consulta:
            resp_reval = self.client.post(f"/api/admin/pedidos/{id_com_dados}/revalidar-pix")
        self.assertEqual(resp_reval.status_code, 200)
        mock_consulta.assert_called_once_with("montae-adm-1", "tx-adm-1", "slug-adm-1")
        self.assertTrue(resp_reval.get_json()["paid"])
        self.assertEqual(resp_reval.get_json()["pedido"]["status"], STATUS_AGUARDANDO_APROVACAO)

        # Pedido sem metadados: retorna 409 orientando confirmação manual
        resp_sem_dados = self.client.post(f"/api/admin/pedidos/{id_sem_dados}/revalidar-pix")
        self.assertEqual(resp_sem_dados.status_code, 409)

        # Confirmação manual pelo admin reativa o pedido expirado
        resp_manual = self.client.post(f"/api/admin/pedidos/{id_sem_dados}/confirmar-pix")
        self.assertEqual(resp_manual.status_code, 200)
        self.assertEqual(resp_manual.get_json()["pedido"]["status"], STATUS_AGUARDANDO_APROVACAO)
        self.assertTrue(resp_manual.get_json()["pedido"]["pago"])
        self.assertEqual(resp_manual.get_json()["pedido"]["forma_pagamento"], "PIX (PAGO E CONFIRMADO)")

    def test_webhook_retorna_400_quando_pagamento_ainda_nao_consta_pago(self):
        pedido_id = self._criar_pedido_pix(order_nsu="montae-wh-unpaid")
        with patch.object(
            app_module,
            "consultar_pagamento_infinitepay",
            return_value=({"paid": False, "capture_method": None}, None),
        ):
            resp = self.client.post(
                "/api/webhooks/infinitepay",
                json={
                    "order_nsu": "montae-wh-unpaid",
                    "transaction_nsu": "tx-unpaid-1",
                    "invoice_slug": "slug-unpaid-1",
                },
            )
        self.assertEqual(resp.status_code, 400)
        with self.app.app_context():
            pedido = db.session.get(Pedido, pedido_id)
            self.assertFalse(pedido.pago)
            self.assertEqual(pedido.transaction_nsu, "tx-unpaid-1")
            self.assertEqual(pedido.invoice_slug, "slug-unpaid-1")


if __name__ == "__main__":
    unittest.main(verbosity=2)
