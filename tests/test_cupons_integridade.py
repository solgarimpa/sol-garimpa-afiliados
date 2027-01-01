"""Testes offline: nenhum voucher inventado, promocao Rakuten com/sem codigo."""
import sys
import unittest
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
import json
import xml.etree.ElementTree as ET

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

from sync_rakuten import coupon_from_xml
from build_cupons_central import normalizar
from sync_cupons_marketplaces import actual_code, record, process, MARKETS, NOW, amazon_official_url, amazon_affiliate_url, parse_amazon_manual


class CupomIntegridade(unittest.TestCase):
    def test_datas_curtas_na_virada(self):
        from sync_cupons_marketplaces import textual_expiry, apply_history
        with patch("sync_cupons_marketplaces.NOW", datetime(2027,1,1,10,tzinfo=timezone.utc)):
            for end in ("31/12", "31/12/26", "31/12/2026"):
                self.assertEqual(textual_expiry("", "Válido até "+end), datetime(2027,1,1,3,tzinfo=timezone.utc))
            self.assertEqual(textual_expiry("", "Válido até 02/01", "2026-12-31T12:00:00Z"), datetime(2027,1,3,3,tzinfo=timezone.utc))
            self.assertIsNone(textual_expiry("Desconto de 12% no pedido", ""))
            row = record("Cupom 12.12 com 10% OFF", "TESTE10", "", "Meliuz", "")
            old = dict(row, observedAt="2026-12-12T15:00:00Z")
            self.assertFalse(apply_history([row], [{"coupons":[old]}])[0])

    def test_publicacao_mais_recente_e_virada_do_ano(self):
        from sync_cupons_marketplaces import apply_history, combine
        with patch("sync_cupons_marketplaces.NOW", datetime(2027,1,1,4,tzinfo=timezone.utc)):
            row = record("Desconto de 25% na loja", "DEZESPORTE15OFF", "", "Meliuz", "")
            dec = "2026-12-31T15:00:00+00:00"
            jan = "2027-01-01T03:15:00+00:00"
            old = [{"coupons":[dict(row, observedAt=dec)]}]
            self.assertEqual(apply_history([row.copy()], old)[0], [])
            for a,b in [(dec,jan),(jan,dec)]:
                rows = combine([dict(row,publishedAt=a),dict(row,publishedAt=b)])
                self.assertEqual(rows[0]["publishedAt"], jan)
                self.assertTrue(apply_history(rows, old)[0])

    def test_historico_preserva_idade_e_rejeita_reaparecimento_sem_data(self):
        from sync_cupons_marketplaces import apply_history
        from datetime import timedelta
        self.assertEqual(actual_code("Ver cupom PEGUECUPOM"), "")
        old = (NOW - timedelta(hours=26)).isoformat()
        row = record("Desconto de 25% na loja", "TESTE25", "", "Meliuz", "")
        past = dict(row, publishedAt=old, observedAt=old)
        kept, hist = apply_history([row.copy()], [{"coupons":[past]}])
        self.assertEqual(kept, [])
        self.assertEqual(apply_history([row.copy()], [{"couponHistory":hist}])[0], [])
        new = dict(row, publishedAt=NOW.isoformat())
        self.assertEqual(len(apply_history([new], [{"couponHistory":hist}])[0]), 1)
        kept, _ = apply_history([row.copy()], [{"coupons":[dict(row, observedAt=old)]}])
        self.assertEqual(kept[0]["firstSeenAt"], old)

    def test_campanhas_fora_de_epoca(self):
        from sync_cupons_marketplaces import apply_history
        with patch("sync_cupons_marketplaces.NOW", datetime(2026,12,29,15,tzinfo=timezone.utc)):
            for code in ("N4T4L3SP3C14L", "BLACKAE2", "AFFBF01"):
                row = record("Desconto de 25% na loja", code, "", "Meliuz", "")
                self.assertEqual(apply_history([row], [])[0], [])
                row["expiresAt"] = "2026-12-31T22:00:00Z"
                self.assertTrue(apply_history([row], [])[0])

    def test_codigo_unico_isolado_no_cartao_correto(self):
        from bs4 import BeautifulSoup
        from sync_cupons_marketplaces import parse_site
        doc = BeautifulSoup("""
          <section><article><h3>Desconto de 10% na loja</h3></article>
          <article><div><h3>Desconto de 20% para compras de produtos selecionados na loja</h3></div>
          <span>Ver cupom TESTE20</span></article></section>""", "html.parser")
        with patch("sync_cupons_marketplaces.get", return_value=doc):
            rows = parse_site(MARKETS["shopee"], "Meliuz")
            self.assertEqual([r["couponCode"] for r in rows], ["", "TESTE20"])
            doc.article.decompose()
            self.assertEqual(parse_site(MARKETS["mercado-livre"], "Meliuz")[0]["couponCode"], "TESTE20")

    def test_rakuten_codigo_real_mantido(self):
        xml = ET.fromstring("""
        <link><advertiserid>88</advertiserid>
        <offerdescription>Desconto para compradores</offerdescription>
        <clickurl>https://click.linksynergy.com/deeplink?id=88</clickurl>
        <couponcode>ECONOMIZE10</couponcode>
        <couponrestriction>Pedido minimo de R$ 100</couponrestriction>
        <offerenddate>2099-01-01T00:00Z</offerenddate></link>""")
        item = coupon_from_xml(xml, {"88": {"loja": "Loja Teste"}})
        self.assertEqual(item["tipo"], "cupom")
        self.assertEqual(item["cupom"], "ECONOMIZE10")
        self.assertEqual(item["descricao"], "Pedido minimo de R$ 100")
        agregado = normalizar(item, "Rakuten", datetime.now(timezone.utc))
        self.assertEqual(agregado["cupom"], "ECONOMIZE10")

    def test_rakuten_promocao_sem_codigo_nao_vira_voucher(self):
        xml = ET.fromstring("""
        <link><advertiserid>88</advertiserid>
        <offerdescription>Desconto aplicado no carrinho</offerdescription>
        <clickurl>https://click.linksynergy.com/deeplink?id=88</clickurl>
        <offerenddate>2099-01-01T00:00Z</offerenddate></link>""")
        item = coupon_from_xml(xml, {"88": {"loja": "Loja Teste"}})
        self.assertEqual(item["tipo"], "promocao")
        self.assertEqual(item["cupom"], "")
        agregado = normalizar(item, "Rakuten", datetime.now(timezone.utc))
        self.assertEqual(agregado["tipo"], "promocao")

    def test_instrucoes_e_nome_de_loja(self):
        for texto in ("ATIVENOLINK", "ACESSEEGANHE", "MAGAZINE"):
            self.assertEqual(actual_code(texto + " Copiar"), "")
            self.assertEqual(record("Cupom de 10% OFF", texto, "", "Meliuz", "")["couponCode"], "")
        self.assertIsNone(record("Cupom Magazine Luiza que funciona!", "MAGAZINE", "", "Meliuz", ""))
        self.assertEqual(actual_code("Pegar cupom Magazine Luiza Pegar cupom NATAL20"), "NATAL20")
        self.assertEqual(actual_code("Pegar cupom " + "A"*40 + " Copiar"), "")

    def test_placeholder_do_worker_nao_vira_codigo(self):
        item = record("Cupom Amazon 35% de desconto", "OFERTANOLINK", "",
                      "Worker existente", "https://exemplo.com")
        self.assertIsNotNone(item)
        self.assertEqual(item["couponCode"], "")
        self.assertEqual(actual_code("OFERTANOLINK Copiar"), "")

    def test_campanhas_sem_validade_confirmada(self):
        with patch("sync_cupons_marketplaces.NOW", datetime(2026, 12, 26, 3, tzinfo=timezone.utc)):
            def oferta(titulo, **datas):
                return record(titulo, "TESTE10", "", "Meliuz", "", **datas)
            self.assertIsNone(oferta("Cupom de Natal 10% OFF"))
            self.assertIsNone(oferta("Natal Amazon com 60% OFF"))
            self.assertIsNotNone(oferta("Cupom de Natal 10% OFF", expiry="2026-12-28T03:00:00Z"))
            self.assertIsNotNone(oferta("Cupom pós-Natal 10% OFF"))
            self.assertIsNone(oferta("Cupom com 10% OFF hoje"))
            self.assertIsNone(oferta("Cupom com 10% OFF hoje", published="2026-12-26T02:59:59Z"))
            item = oferta("Cupom com 10% OFF hoje", published="2026-12-26T03:00:00Z")
            self.assertEqual(item["expiresAt"], "2026-12-27T03:00:00+00:00")

    def test_validade_explicita_no_texto(self):
        from datetime import datetime, timezone
        with patch("sync_cupons_marketplaces.NOW", datetime(2026, 12, 13, 9, tzinfo=timezone.utc)):
            self.assertIsNone(record("Cupom Mercado Livre 12% OFF", "MELHORESOFERTAS",
                                     "Válido somente em 12/12/2026", "Worker", "https://exemplo.com"))
            item = record("Cupom Mercado Livre 12% OFF", "NOVO123",
                          "Válido até 13/12/2026", "Worker", "https://exemplo.com")
            self.assertEqual(item["expiresAt"], "2026-12-14T03:00:00+00:00")

    def test_campanha_encerrada_sem_validade_e_codigo_sem_data(self):
        from datetime import datetime, timezone
        with patch("sync_cupons_marketplaces.NOW", datetime(2026, 12, 13, 9, tzinfo=timezone.utc)):
            self.assertIsNone(record("Cupom Amazon com até 60% OFF no 12.12 de Natal",
                                     "CUPOM1212", "", "Meliuz", "https://exemplo.com"))
            self.assertIsNotNone(record("Cupom Shopee R$ 20 OFF", "NOVO1212", "",
                                        "Worker", "https://exemplo.com"))
            self.assertIsNotNone(record("Cupom Amazon com até 60% OFF no 12.12 de Natal",
                                        "CUPOM1212", "", "Meliuz", "https://exemplo.com",
                                        expiry="2026-12-15T00:00:00Z"))

    def test_rotulo_resgate_nao_e_codigo(self):
        item = record("Beleza com 10% OFF em itens selecionados", "RESGATEAQUI", "",
                      "Meliuz", "https://exemplo.com")
        self.assertEqual(item["couponCode"], "")

    def test_codigo_valido_nao_e_removido(self):
        item = record("Cupom Shopee R$ 20 OFF", "TESTE20", "",
                      "Meliuz", "https://exemplo.com")
        self.assertEqual(item["couponCode"], "TESTE20")

    def test_origem_do_cupom_preservada_no_json_sem_exibir_fonte(self):
        origem = "https://www.meliuz.com.br/desconto/cupom-ifood"
        item = record("Cupom iFood 10% de desconto", "TESTE1234", "", "Meliuz", origem)
        self.assertIsNotNone(item)
        with TemporaryDirectory() as pasta:
            with patch("sync_cupons_marketplaces.OUTPUT", Path(pasta)), \
                 patch("sync_cupons_marketplaces.parse_site", return_value=[item]), \
                 patch("sync_cupons_marketplaces.parse_worker", return_value=[]), \
                 patch("sync_cupons_marketplaces.parse_seletronic_ifood", return_value=[]):
                self.assertTrue(process("ifood", MARKETS["ifood"]))
            dados = json.loads((Path(pasta) / "ifood-cupons.json").read_text(encoding="utf-8"))
            self.assertEqual(dados["coupons"][0]["sourceUrl"], origem)
            self.assertEqual(dados["coupons"][0]["sources"], [])

    def test_textos_de_botao_nao_viram_codigos_amazon(self):
        for placeholder in ("CUPOMAUTOMATICO", "PROMONOLINK", "PEGUEAQUI",
                            "CONFIRANOLINK", "GANHEAQUI", "ATIVEAPROMO",
                            "APROVEITEAQUI", "DESCONTOJAATIVO", "CLIQUEEGANHE"):
            with self.subTest(placeholder=placeholder):
                item = record("Desconto Amazon de 10% para produtos", placeholder,
                              "Confira as condições", "Meliuz", "https://exemplo.com")
                self.assertEqual(item["couponCode"], "")

    def test_amazon_sem_codigo_quando_desconto_resgatado_no_produto(self):
        item = record("Cupom Amazon R$ 50 OFF", "CUPOMPS5",
                      "Não é necessário inserir código, basta ativar no produto.",
                      "Meliuz", "https://exemplo.com")
        self.assertEqual(item["couponCode"], "")

    def test_link_especifico_so_aceita_amazon_brasil(self):
        self.assertTrue(amazon_official_url("https://www.amazon.com.br/dp/B012345678"))
        for url in ("https://www.amazon.com.br.evil.example/dp/B01",
                    "https://www.meliuz.com.br/desconto/amazon",
                    "http://www.amazon.com.br/dp/B01",
                    "https://www.amazon.com.br/"):
            self.assertEqual(amazon_official_url(url), "")

    def test_link_de_afiliado_so_aceita_id_da_sol_garimpa(self):
        valido = "https://www.amazon.com.br/blackfriday/2?tag=solgarimpaofe-20"
        self.assertEqual(amazon_affiliate_url(valido), valido)
        for invalido in (
            "https://www.amazon.com.br/blackfriday/2",
            "https://www.amazon.com.br/blackfriday/2?tag=afiliadoalheio-20",
            "https://www.amazon.com.br.evil.example/dp/B012345678?tag=solgarimpaofe-20",
            "https://www.meliuz.com.br/amazon?tag=solgarimpaofe-20",
        ):
            self.assertEqual(amazon_affiliate_url(invalido), "")

    def test_cadastro_manual_sem_tag_nao_e_publicado(self):
        with TemporaryDirectory() as pasta:
            destino = Path(pasta) / "docs" / "central"
            destino.mkdir(parents=True)
            (destino / "amazon-ofertas-oficiais.json").write_text(
                json.dumps({"offers": [{
                    "title": "Oferta Amazon R$ 20 OFF em produtos selecionados",
                    "couponCode": "TESTE20",
                    "description": "Oferta sem link rastreado",
                    "checkedAt": NOW.isoformat(),
                    "affiliateUrl": "https://www.amazon.com.br/dp/B012345678"
                }]}), encoding="utf-8")
            with patch("sync_cupons_marketplaces.ROOT", Path(pasta)):
                self.assertEqual(parse_amazon_manual(), [])

    def test_cadastro_manual_exibe_link_amazon_sem_alegar_validacao(self):
        with TemporaryDirectory() as pasta:
            destino = Path(pasta) / "docs" / "central"
            destino.mkdir(parents=True)
            (destino / "amazon-ofertas-oficiais.json").write_text(
                json.dumps({"offers": [{
                    "title": "Oferta Amazon R$ 20 OFF em produtos selecionados",
                    "couponCode": "TESTE20",
                    "description": "Oferta localizada no site oficial",
                    "checkedAt": NOW.isoformat(),
                    "affiliateUrl": "https://www.amazon.com.br/dp/B012345678?tag=solgarimpaofe-20"
                }]}), encoding="utf-8")
            with patch("sync_cupons_marketplaces.ROOT", Path(pasta)):
                items = parse_amazon_manual()
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["status"], "unverified")
        self.assertEqual(items[0]["affiliateUrl"], "https://www.amazon.com.br/dp/B012345678?tag=solgarimpaofe-20")


if __name__ == "__main__":
    unittest.main()
