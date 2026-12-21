import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, cast

import backend.config as config
import backend.database as database
import backend.settings as settings_mod
from backend.analytics import get_detailed_stats, get_month_calendar, get_overview_stats, get_year_calendar
from backend.config import is_production
from backend.database import db_session, init_db, upsert_trades
from backend.settings import get_all_settings, update_settings
from scripts.import_trades import parse_datetime_str, parse_ibkr_activity_statement_csv


class TestIBKRJournal(unittest.TestCase):
    def setUp(self):
        """Creates an isolated temporary SQLite database for each test run."""
        self.tmp_db = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        self.test_db_path = Path(self.tmp_db.name)
        self.tmp_db.close()

        self.orig_db_path = config.DB_PATH
        config.DB_PATH = self.test_db_path
        database.DB_PATH = self.test_db_path
        init_db()

        from backend.scheduler import scheduler

        scheduler.last_sync_time = None
        scheduler.last_api_sync_time = None
        scheduler.last_trades_count = 0

    def tearDown(self):
        from backend.scheduler import scheduler

        scheduler.last_sync_time = None
        scheduler.last_api_sync_time = None
        scheduler.last_trades_count = 0

        config.DB_PATH = self.orig_db_path
        database.DB_PATH = self.orig_db_path
        if self.test_db_path.exists():
            try:
                self.test_db_path.unlink()
            except Exception:
                pass

    def test_database_init(self):
        """Verifies SQLite tables and columns exist."""
        with db_session() as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT name FROM sqlite_master WHERE type='table';")
            tables = [r["name"] for r in cursor.fetchall()]
            self.assertIn("trades", tables)
            self.assertIn("sync_history", tables)

            cursor.execute("PRAGMA table_info(trades);")
            cols = [r["name"] for r in cursor.fetchall()]
            self.assertIn("order_type", cols)
            self.assertIn("exchange", cols)
            self.assertIn("asset_category", cols)

    def test_upsert_trades_idempotence(self):
        """Ensures trades can be upserted repeatedly without creating duplicate rows."""
        trades = [
            {
                "ib_exec_id": "EXEC_1001",
                "trade_id": "T1001",
                "account_id": "U123456",
                "symbol": "NVDA",
                "description": "NVIDIA CORP",
                "asset_category": "STK",
                "currency": "EUR",
                "buy_sell": "BUY",
                "quantity": 10.0,
                "trade_price": 120.0,
                "trade_money": 1200.0,
                "proceeds": -1200.0,
                "ib_commission": 1.5,
                "realized_pnl": 50.0,
                "trade_date": "2024-05-10",
                "trade_time": "14:30:00",
                "trade_date_time": "2024-05-10T14:30:00",
                "open_close_indicator": "C",
                "order_type": "LMT",
                "exchange": "NASDAQ",
            }
        ]

        count1 = upsert_trades(trades)
        self.assertEqual(count1, 1)

        # Second upsert with updated PnL
        trades[0]["realized_pnl"] = 75.0
        count2 = upsert_trades(trades)
        self.assertEqual(count2, 1)

        with db_session() as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT COUNT(*) as total, realized_pnl FROM trades WHERE ib_exec_id = 'EXEC_1001';")
            row = cursor.fetchone()
            self.assertEqual(row["total"], 1)
            self.assertEqual(row["realized_pnl"], 75.0)

    def test_analytics_calculations(self):
        """Verifies analytics computation for overview, calendars, and detailed stats."""
        sample_trades = [
            {
                "ib_exec_id": "EXEC_W1",
                "trade_id": "TW1",
                "account_id": "U123456",
                "symbol": "AAPL",
                "description": "APPLE INC",
                "asset_category": "STK",
                "currency": "EUR",
                "buy_sell": "SELL",
                "quantity": 5.0,
                "trade_price": 180.0,
                "trade_money": 900.0,
                "proceeds": 900.0,
                "ib_commission": 1.0,
                "realized_pnl": 100.0,
                "trade_date": "2024-05-15",
                "trade_time": "15:00:00",
                "trade_date_time": "2024-05-15T15:00:00",
                "open_close_indicator": "C",
                "order_type": "LMT",
                "exchange": "NASDAQ",
            },
            {
                "ib_exec_id": "EXEC_L1",
                "trade_id": "TL1",
                "account_id": "U123456",
                "symbol": "TSLA",
                "description": "TESLA INC",
                "asset_category": "STK",
                "currency": "EUR",
                "buy_sell": "SELL",
                "quantity": 2.0,
                "trade_price": 200.0,
                "trade_money": 400.0,
                "proceeds": 400.0,
                "ib_commission": 1.0,
                "realized_pnl": -40.0,
                "trade_date": "2024-05-15",
                "trade_time": "16:00:00",
                "trade_date_time": "2024-05-15T16:00:00",
                "open_close_indicator": "C",
                "order_type": "MKT",
                "exchange": "NASDAQ",
            },
        ]

        upsert_trades(sample_trades)

        ov = get_overview_stats()
        self.assertEqual(ov["total_trades"], 2)
        self.assertEqual(ov["winning_trades"], 1)
        self.assertEqual(ov["losing_trades"], 1)
        self.assertEqual(ov["win_rate"], 50.0)
        self.assertEqual(ov["net_pnl"], 60.0)
        self.assertEqual(ov["realized_rr"], 2.5)

        detailed = get_detailed_stats()
        self.assertIn("holding_durations", detailed)
        self.assertIn("order_types", detailed)
        self.assertEqual(len(detailed["symbols"]), 2)

    def test_calendar_grouping_and_pnl(self):
        """Verifies calendar groups multi-fill executions into round trips and includes entry commissions in net PnL."""
        sample_trades = [
            # Trade 1: QQQ 747 C (Buy 2 in two fills, Sell 2 in two partial fills) -> 1 Round trip trade
            {
                "ib_exec_id": "E1",
                "trade_id": "T1",
                "account_id": "U123",
                "symbol": "QQQ 747 C",
                "asset_category": "OPT",
                "currency": "EUR",
                "buy_sell": "BUY",
                "quantity": 1.0,
                "trade_price": 0.56,
                "ib_commission": 0.91,
                "realized_pnl": 0.0,
                "trade_date": "2026-09-30",
                "trade_time": "16:48:30",
                "open_close_indicator": "O",
            },
            {
                "ib_exec_id": "E2",
                "trade_id": "T2",
                "account_id": "U123",
                "symbol": "QQQ 747 C",
                "asset_category": "OPT",
                "currency": "EUR",
                "buy_sell": "BUY",
                "quantity": 1.0,
                "trade_price": 0.56,
                "ib_commission": 0.29,
                "realized_pnl": 0.0,
                "trade_date": "2026-09-30",
                "trade_time": "16:48:30",
                "open_close_indicator": "O",
            },
            # FX auto-conversion (should be excluded from trade count)
            {
                "ib_exec_id": "E3",
                "trade_id": "T3",
                "account_id": "U123",
                "symbol": "EUR.USD",
                "asset_category": "CASH",
                "currency": "USD",
                "buy_sell": "BUY",
                "quantity": 56.57,
                "trade_price": 1.14,
                "ib_commission": 0.0,
                "realized_pnl": 0.0,
                "trade_date": "2026-09-30",
                "trade_time": "16:48:31",
                "open_close_indicator": "O",
            },
            # Partial Exit 1 of Trade 1
            {
                "ib_exec_id": "E4",
                "trade_id": "T4",
                "account_id": "U123",
                "symbol": "QQQ 747 C",
                "asset_category": "OPT",
                "currency": "EUR",
                "buy_sell": "SELL",
                "quantity": 1.0,
                "trade_price": 0.59,
                "ib_commission": 0.76,
                "realized_pnl": 0.98,
                "trade_date": "2026-09-30",
                "trade_time": "16:50:41",
                "open_close_indicator": "C",
            },
            # Partial Exit 2 of Trade 1
            {
                "ib_exec_id": "E5",
                "trade_id": "T5",
                "account_id": "U123",
                "symbol": "QQQ 747 C",
                "asset_category": "OPT",
                "currency": "EUR",
                "buy_sell": "SELL",
                "quantity": 1.0,
                "trade_price": 0.58,
                "ib_commission": 0.91,
                "realized_pnl": 0.56,
                "trade_date": "2026-09-30",
                "trade_time": "16:51:48",
                "open_close_indicator": "C",
            },
            # Trade 2: QQQ 748 C (Buy 3, Sell 3) -> 1 Round trip trade
            {
                "ib_exec_id": "E6",
                "trade_id": "T6",
                "account_id": "U123",
                "symbol": "QQQ 748 C",
                "asset_category": "OPT",
                "currency": "EUR",
                "buy_sell": "BUY",
                "quantity": 3.0,
                "trade_price": 0.44,
                "ib_commission": 1.80,
                "realized_pnl": 0.0,
                "trade_date": "2026-09-30",
                "trade_time": "17:32:35",
                "open_close_indicator": "O",
            },
            {
                "ib_exec_id": "E7",
                "trade_id": "T7",
                "account_id": "U123",
                "symbol": "QQQ 748 C",
                "asset_category": "OPT",
                "currency": "EUR",
                "buy_sell": "SELL",
                "quantity": 3.0,
                "trade_price": 0.42,
                "ib_commission": 1.35,
                "realized_pnl": -8.46,
                "trade_date": "2026-09-30",
                "trade_time": "17:34:00",
                "open_close_indicator": "C",
            },
        ]
        upsert_trades(sample_trades)

        month_cal = get_month_calendar(2026, 9)
        day_30 = month_cal["daily_map"].get("2026-09-30")
        self.assertIsNotNone(day_30)
        # 2 round-trip trades (not 3 closing fills, and excluding CASH)
        self.assertEqual(day_30["count"], 2)
        # Total net pnl: 0.98 + 0.56 - 8.46 = -6.92
        # Total commissions: 0.91 + 0.29 + 0.76 + 0.91 + 1.80 + 1.35 = 6.02
        self.assertEqual(day_30["commissions"], 6.02)
        self.assertEqual(day_30["pnl"], -6.92)

        year_cal = get_year_calendar(2026)
        self.assertEqual(year_cal["total_trades"], 2)
        self.assertEqual(year_cal["total_net_pnl"], -6.92)

    def test_import_script_parsers(self):
        """Tests parsing logic for IBKR Activity Statement and Generic Flex CSVs."""
        sample_activity = """Trades,Header,DataDiscriminator,Asset Category,Currency,Symbol,Date/Time,Quantity,T. Price,C. Price,Proceeds,Comm/Fee,Realized P/L,MTM P/L,Code
Trades,Data,Order,Stocks,EUR,NVDA,"2023-01-15, 15:30:00",10,180.50,180.50,-1805.00,-1.50,120.00,0,O
Trades,Data,Order,Equity and Index Options,EUR,SPY 230120C400000,"2023-01-16, 16:00:00",1,3.20,3.20,-320.00,-0.80,-50.00,0,C
"""
        trades = parse_ibkr_activity_statement_csv(sample_activity.splitlines())
        self.assertEqual(len(trades), 2)
        self.assertEqual(trades[0]["symbol"], "NVDA")
        self.assertEqual(trades[0]["asset_category"], "STK")
        self.assertEqual(trades[1]["asset_category"], "OPT")

        # Test full Activity Statement where Trades starts deep after NAV/Account sections
        sample_full_activity = """Statement,Header,Field Name,Field Value
Statement,Data,BrokerName,Interactive Brokers Ireland Limited
Account Information,Header,Field Name,Field Value
Account Information,Data,Account,U6920617
Account Information,Data,Base Currency,EUR
Forex Balances,Header,Asset Class,Currency,Currency,Quantity,Cost Price,Cost Basis,Close Price,Value
Forex Balances,Data,Forex,CAD,CAD,0,0,0,0.684,0
Net Asset Value,Header,Asset Class,Prior Total,Current Long,Current Short,Current Total,Change
Net Asset Value,Data,Stock,641.46,1342.39,0,1342.39,700.92
Trades,Header,DataDiscriminator,Asset Category,Currency,Symbol,Date/Time,Quantity,T. Price,C. Price,Proceeds,Comm/Fee,Basis,Realized P/L,MTM P/L,Code
Trades,Data,Order,Stocks,CAD,AFM,"2023-01-20, 14:42:59",50,1,1,-50,-0.27,50.27,0,0,O
Trades,Data,Order,Stocks,CAD,NGEX,"2023-03-08, 10:31:47",-16,3.24,3.27,51.84,-0.2656,-50.3368,1.2376,-0.48,C
Trades,Header,DataDiscriminator,Asset Category,Currency,Symbol,Date/Time,Quantity,T. Price,,Proceeds,Comm in EUR,,,MTM in EUR,Code
Trades,Data,Order,Forex,AUD,EUR.AUD,"2023-12-14, 12:18:41",-77,1.63815,,126.13755,-1.83912,,,-0.130516,
"""
        full_trades = parse_ibkr_activity_statement_csv(sample_full_activity.splitlines())
        self.assertEqual(len(full_trades), 3)
        self.assertEqual(full_trades[0]["account_id"], "U6920617")
        self.assertEqual(full_trades[0]["symbol"], "AFM")
        self.assertEqual(full_trades[1]["symbol"], "NGEX")
        self.assertEqual(full_trades[1]["raw_currency"], "CAD")
        self.assertEqual(full_trades[1]["raw_realized_pnl"], 1.2376)
        self.assertEqual(full_trades[1]["realized_pnl"], 0.8465)  # 1.2376 CAD * 0.684 CAD/EUR
        self.assertEqual(full_trades[2]["symbol"], "EUR.AUD")
        self.assertEqual(full_trades[2]["asset_category"], "CASH")
        self.assertEqual(full_trades[2]["ib_commission"], 1.83912)

        t_date, t_time, t_iso = parse_datetime_str("2023-05-12, 14:32:00")
        self.assertEqual(t_date, "2023-05-12")
        self.assertEqual(t_time, "14:32:00")
        self.assertEqual(t_iso, "2023-05-12T14:32:00")

    def test_multilingual_and_semicolon_statements(self):
        """Tests Spanish IBKR Activity Statement, semicolon delimiter, and European comma numbers."""
        from scripts.import_trades import clean_num, parse_csv_cash_transactions, parse_ibkr_activity_statement_csv

        # Test clean_num with European commas, thousands dots, accounting parentheses, and Russian space/ruble formats
        self.assertEqual(clean_num("180,50"), 180.50)
        self.assertEqual(clean_num("-180,50"), -180.50)
        self.assertEqual(clean_num("(180,50)"), -180.50)
        self.assertEqual(clean_num("1.234,56"), 1234.56)
        self.assertEqual(clean_num("1,234.56"), 1234.56)
        self.assertEqual(clean_num("(1,234.56)"), -1234.56)
        self.assertEqual(clean_num("100 €"), 100.0)
        self.assertEqual(clean_num("1 234,56 ₽"), 1234.56)
        self.assertEqual(clean_num("1\u00a0234,56 руб"), 1234.56)
        self.assertEqual(clean_num("-1 234,56"), -1234.56)
        self.assertEqual(clean_num("1'234.56 CHF"), 1234.56)
        self.assertEqual(clean_num("1’234’567.89"), 1234567.89)

        # Spanish Activity statement with semicolon delimiters
        spanish_activity_semicolon = """Informe;Encabezado;Nombre de campo;Valor de campo
Informe;Datos;BrokerName;Interactive Brokers Ireland Limited
Información de la cuenta;Encabezado;Nombre de campo;Valor de campo
Información de la cuenta;Datos;Cuenta;U1234567
Información de la cuenta;Datos;Divisa principal;EUR
Depósitos y retiradas;Encabezado;Divisa;Fecha de liquidación;Descripción;Importe
Depósitos y retiradas;Datos;EUR;2023-05-10;Transferencia bancaria;5000,00
Operaciones;Encabezado;Discriminador de datos;Categoría del activo;Divisa;Símbolo;Fecha/Hora;Cantidad;Precio de trans.;Ingresos;Comisión/Tarifa;P/G realizada;Código
Operaciones;Datos;Orden;Stocks;EUR;SAN;2023-05-12, 11:30:00;100;3,45;-345,00;-1,25;0,00;O
Operaciones;Datos;Orden;Stocks;EUR;SAN;2023-05-15, 14:00:00;-100;3,80;380,00;-1,25;35,00;C
"""
        trades = parse_ibkr_activity_statement_csv(spanish_activity_semicolon.splitlines())
        self.assertEqual(len(trades), 2)
        self.assertEqual(trades[0]["symbol"], "SAN")
        self.assertEqual(trades[0]["buy_sell"], "BUY")
        self.assertEqual(trades[0]["quantity"], 100.0)
        self.assertEqual(trades[0]["trade_price"], 3.45)
        self.assertEqual(trades[0]["account_id"], "U1234567")
        self.assertEqual(trades[1]["buy_sell"], "SELL")
        self.assertEqual(trades[1]["realized_pnl"], 35.0)

        cash = parse_csv_cash_transactions(spanish_activity_semicolon.splitlines())
        self.assertEqual(len(cash), 1)
        self.assertEqual(cash[0]["amount"], 5000.0)
        self.assertEqual(cash[0]["type"], "DEPOSIT")

        # German Activity statement
        german_activity = """Kontoauszug,Kopfzeile,Feldname,Feldwert
Kontoinformationen,Daten,Konto,U7891234
Kontoinformationen,Daten,Basiswährung,EUR
Ein- und Auszahlungen,Kopfzeile,Währung,Valutadatum,Beschreibung,Betrag
Ein- und Auszahlungen,Daten,EUR,2023-06-01,Banküberweisung,10000.00
Transaktionen,Kopfzeile,Datenunterscheider,Anlageklasse,Währung,Symbol,Datum/Uhrzeit,Menge,Kurs,Erlös,Gebühr,Gewinn/Verlust,Code
Transaktionen,Daten,Auftrag,Aktien,EUR,SAP,"2023-06-02, 09:15:00",50,110.50,-5525.00,-2.00,0.00,O
Transaktionen,Daten,Auftrag,Aktien,EUR,SAP,"2023-06-05, 16:30:00",-50,115.00,5750.00,-2.00,225.00,C
"""
        german_trades = parse_ibkr_activity_statement_csv(german_activity.splitlines())
        self.assertEqual(len(german_trades), 2)
        self.assertEqual(german_trades[0]["symbol"], "SAP")
        self.assertEqual(german_trades[0]["trade_price"], 110.50)
        self.assertEqual(german_trades[1]["realized_pnl"], 225.0)

        # French Activity statement
        french_activity = """Relevé,En-tête,Nom de champ,Valeur de champ
Informations sur le compte,Données,Compte,U4567890
Informations sur le compte,Données,Devise de base,EUR
Dépôts et retraits,En-tête,Devise,Date de règlement,Description,Montant
Dépôts et retraits,Données,EUR,2023-07-01,Virement entrant,3000.00
Opérations,En-tête,Discriminateur de données,Classe d'actif,Devise,Symbole,Date/Heure,Quantité,Prix,Produit,Commission,P&L réalisé,Code
Opérations,Données,Ordre,Actions,EUR,BNP,"2023-07-03, 10:00:00",100,55.00,-5500.00,-1.50,0.00,O
Opérations,Données,Ordre,Actions,EUR,BNP,"2023-07-04, 15:00:00",-100,58.00,5800.00,-1.50,300.00,C
"""
        french_trades = parse_ibkr_activity_statement_csv(french_activity.splitlines())
        self.assertEqual(len(french_trades), 2)
        self.assertEqual(french_trades[0]["symbol"], "BNP")
        self.assertEqual(french_trades[1]["realized_pnl"], 300.0)

        # Chinese Activity statement
        chinese_activity = """对账单,表头,字段名称,字段值
账户信息,数据,账户,U8888888
账户信息,数据,基准货币,EUR
交易,表头,数据分类,资产类别,货币,代码,日期/时间,数量,价格,收入,佣金,已实现盈亏,代码
交易,数据,订单,股票,EUR,BABA,"2023-08-01, 14:00:00",200,80.00,-16000.00,-3.00,0.00,O
交易,数据,订单,股票,EUR,BABA,"2023-08-02, 17:00:00",-200,85.00,17000.00,-3.00,1000.00,C
"""
        chinese_trades = parse_ibkr_activity_statement_csv(chinese_activity.splitlines())
        self.assertEqual(len(chinese_trades), 2)
        self.assertEqual(chinese_trades[0]["symbol"], "BABA")
        self.assertEqual(chinese_trades[1]["realized_pnl"], 1000.0)

        # Italian Activity statement
        italian_activity = """Estratto conto,Intestazione,Nome campo,Valore campo
Informazioni sul conto,Dati,Conto,U3333333
Informazioni sul conto,Dati,Valuta di base,EUR
Operazioni,Intestazione,Discriminatore di dati,Classe di attività,Valuta,Simbolo,Data/Ora,Quantità,Prezzo,Ricavo,Commissione,P&L realizzato,Codice
Operazioni,Dati,Ordine,Azioni,EUR,ENEL,"2023-09-01, 10:00:00",500,6.20,-3100.00,-2.50,0.00,O
Operazioni,Dati,Ordine,Azioni,EUR,ENEL,"2023-09-05, 12:00:00",-500,6.50,3250.00,-2.50,150.00,C
"""
        italian_trades = parse_ibkr_activity_statement_csv(italian_activity.splitlines())
        self.assertEqual(len(italian_trades), 2)
        self.assertEqual(italian_trades[0]["symbol"], "ENEL")
        self.assertEqual(italian_trades[1]["realized_pnl"], 150.0)

        # Portuguese Activity statement
        portuguese_activity = """Extrato,Cabeçalho,Nome do campo,Valor do campo
Informações da conta,Dados,Conta,U2222222
Informações da conta,Dados,Moeda base,EUR
Operações,Cabeçalho,Discriminador de dados,Classe de ativos,Moeda,Símbolo,Data/Hora,Quantidade,Preço,Receita,Comissão,P&L realizado,Código
Operações,Dados,Ordem,Ações,EUR,EDP,"2023-09-10, 11:00:00",300,4.10,-1230.00,-1.50,0.00,O
Operações,Dados,Ordem,Ações,EUR,EDP,"2023-09-12, 16:00:00",-300,4.35,1305.00,-1.50,75.00,C
"""
        portuguese_trades = parse_ibkr_activity_statement_csv(portuguese_activity.splitlines())
        self.assertEqual(len(portuguese_trades), 2)
        self.assertEqual(portuguese_trades[0]["symbol"], "EDP")
        self.assertEqual(portuguese_trades[1]["realized_pnl"], 75.0)

        # Russian Activity statement
        russian_activity = """Отчет,Заголовок,Имя поля,Значение поля
Информация об аккаунте,Данные,Аккаунт,U1111111
Информация об аккаунте,Данные,Базовая валюта,EUR
Сделки,Заголовок,Классификатор данных,Класс активов,Валюта,Символ,Дата/Время,Количество,Цена,Выручка,Комиссия,Реализованная прибыль,Код
Сделки,Данные,Заказ,Акции,EUR,YNDX,"2023-09-15, 13:00:00",100,20.00,-2000.00,-2.00,0.00,O
Сделки,Данные,Заказ,Акции,EUR,YNDX,"2023-09-18, 15:00:00",-100,22.00,2200.00,-2.00,200.00,C
"""
        russian_trades = parse_ibkr_activity_statement_csv(russian_activity.splitlines())
        self.assertEqual(len(russian_trades), 2)
        self.assertEqual(russian_trades[0]["symbol"], "YNDX")
        self.assertEqual(russian_trades[1]["realized_pnl"], 200.0)

    def test_settings_persistence(self):
        """Tests reading and updating settings."""
        with tempfile.NamedTemporaryFile(suffix=".json", delete=False) as tmp_set:
            settings_file = Path(tmp_set.name)
        tmp_set.close()

        orig_path = settings_mod.SETTINGS_PATH
        settings_mod.SETTINGS_PATH = settings_file

        try:
            updated = update_settings({"starting_capital": 50000.0, "ignore_ui_key": "val"})
            self.assertEqual(updated["starting_capital"], 50000.0)
            self.assertNotIn("ignore_ui_key", updated)

            loaded = get_all_settings()
            self.assertEqual(loaded["starting_capital"], 50000.0)
            self.assertNotIn("ignore_ui_key", loaded)
        finally:
            settings_mod.SETTINGS_PATH = orig_path
            if settings_file.exists():
                settings_file.unlink()

    def test_environment_auto_sync_toggle(self):
        """Tests that dev/debug mode disables automatic sync, while prod enables it."""
        orig_env = config.ENVIRONMENT
        orig_debug = config.DEBUG
        try:
            config.ENVIRONMENT = "dev"
            config.DEBUG = False
            self.assertFalse(is_production())

            config.ENVIRONMENT = "debug"
            self.assertFalse(is_production())

            config.ENVIRONMENT = "prod"
            config.DEBUG = False
            self.assertTrue(is_production())

            config.ENVIRONMENT = "prod"
            config.DEBUG = True
            self.assertFalse(is_production())
        finally:
            config.ENVIRONMENT = orig_env
            config.DEBUG = orig_debug

    def test_sync_gap_detection(self):
        """Verifies 7-day sync gap detection for old trades or sync history."""
        from datetime import datetime, timedelta, timezone
        from backend.scheduler import scheduler

        # 1. No data in DB => has_sync_gap True (prompts initial import)
        status = scheduler.get_status()
        self.assertTrue(status["has_sync_gap"])
        self.assertGreaterEqual(status["gap_days"], 7)

        # 2. Add a trade from 10 days ago
        ten_days_ago = (datetime.now(timezone.utc) - timedelta(days=10)).date().isoformat()
        upsert_trades(
            [
                {
                    "ib_exec_id": "EXEC_OLD_1",
                    "trade_id": "T_OLD",
                    "account_id": "U123456",
                    "symbol": "AAPL",
                    "description": "APPLE INC",
                    "asset_category": "STK",
                    "currency": "EUR",
                    "buy_sell": "BUY",
                    "quantity": 1.0,
                    "trade_price": 150.0,
                    "trade_money": 150.0,
                    "proceeds": -150.0,
                    "ib_commission": 1.0,
                    "realized_pnl": 0.0,
                    "trade_date": ten_days_ago,
                    "trade_time": "10:00:00",
                    "trade_date_time": f"{ten_days_ago}T10:00:00",
                    "open_close_indicator": "O",
                    "order_type": "MKT",
                    "exchange": "NASDAQ",
                }
            ]
        )

        status = scheduler.get_status()
        self.assertTrue(status["has_sync_gap"])
        self.assertGreaterEqual(status["gap_days"], 7)

        # 3. Add recent manual import to sync_history => gap cleared
        with db_session() as conn:
            cursor = conn.cursor()
            cursor.execute("""
                INSERT INTO sync_history (sync_type, status, trades_count, completed_at)
                VALUES ('manual_import', 'success', 1, CURRENT_TIMESTAMP);
            """)

        status = scheduler.get_status()
        self.assertFalse(status["has_sync_gap"])
        self.assertLess(status["gap_days"], 7)

    def test_vacation_and_downtime_sync_gap(self):
        """
        Tests the vacation scenario (>31 days away):
        1. Last sync was 35 days ago.
        2. Flex sync runs today (fetching only last 7 days).
        3. A sync_gaps record is created and persists has_sync_gap = True despite recent sync.
        4. Manual statement import resolves the gap.
        """
        from datetime import datetime, timedelta, timezone
        from backend.scheduler import scheduler

        now = datetime.now(timezone.utc)
        thirty_five_days_ago = (now - timedelta(days=35)).isoformat()

        # Previous sync was 35 days ago
        with db_session() as conn:
            cursor = conn.cursor()
            cursor.execute(
                """
                INSERT INTO sync_history (sync_type, status, trades_count, completed_at)
                VALUES ('scheduled', 'success', 10, ?);
            """,
                (thirty_five_days_ago,),
            )

        # Simulate fresh Flex sync running today
        with db_session() as conn:
            cursor = conn.cursor()
            # Gap detection simulates what execute_sync does
            cursor.execute("SELECT MAX(completed_at) as last_completed FROM sync_history WHERE status = 'success';")
            sr = cursor.fetchone()
            prev_dt = datetime.fromisoformat(sr["last_completed"])
            prev_tz = prev_dt if prev_dt.tzinfo else prev_dt.replace(tzinfo=timezone.utc)
            days_diff = (now - prev_tz).days
            if days_diff > 7:
                cursor.execute(
                    """
                    INSERT INTO sync_gaps (gap_days, from_date, to_date)
                    VALUES (?, ?, ?);
                """,
                    (days_diff, prev_tz.isoformat(), now.isoformat()),
                )

            cursor.execute("""
                INSERT INTO sync_history (sync_type, status, trades_count, completed_at)
                VALUES ('scheduled', 'success', 2, CURRENT_TIMESTAMP);
            """)

        scheduler.last_sync_time = now

        # Gap is detected despite having just synced!
        status = scheduler.get_status()
        self.assertTrue(status["has_sync_gap"])
        self.assertEqual(status["gap_days"], 35)
        self.assertIsNotNone(status["gap_from"])
        self.assertIsNotNone(status["gap_to"])

        # Manual CSV/XML statement import resolves the gap
        with db_session() as conn:
            cursor = conn.cursor()
            cursor.execute("UPDATE sync_gaps SET resolved_at = CURRENT_TIMESTAMP WHERE resolved_at IS NULL;")
            cursor.execute(
                "INSERT INTO sync_history (sync_type, status, trades_count, completed_at) VALUES ('manual_import', 'success', 50, CURRENT_TIMESTAMP);"
            )

        status = scheduler.get_status()
        self.assertFalse(status["has_sync_gap"])

    def test_dismiss_sync_gap_when_no_trades(self):
        """Verifies dismissing sync gap when user had 0 trades during vacation/outage."""
        from datetime import datetime, timedelta, timezone
        from backend.scheduler import scheduler

        now = datetime.now(timezone.utc)
        with db_session() as conn:
            cursor = conn.cursor()
            cursor.execute(
                """
                INSERT INTO sync_gaps (gap_days, from_date, to_date)
                VALUES (40, ?, ?);
            """,
                ((now - timedelta(days=40)).isoformat(), now.isoformat()),
            )

        # Gap is active
        status = scheduler.get_status()
        self.assertTrue(status["has_sync_gap"])
        self.assertEqual(status["gap_days"], 40)

        # User dismisses gap (0 trades)
        with db_session() as conn:
            cursor = conn.cursor()
            cursor.execute("UPDATE sync_gaps SET resolved_at = CURRENT_TIMESTAMP WHERE resolved_at IS NULL;")
            cursor.execute(
                "INSERT INTO sync_history (sync_type, status, trades_count, completed_at) VALUES ('gap_dismiss', 'success', 0, CURRENT_TIMESTAMP);"
            )

        scheduler.last_sync_time = now
        status = scheduler.get_status()
        self.assertFalse(status["has_sync_gap"])
        self.assertEqual(status["cooldown_remaining_seconds"], 0)
        self.assertEqual(scheduler.get_cooldown_remaining_seconds(), 0)

    def test_cash_transactions_and_account_equity(self):
        """Verifies cash transactions tracking, starting capital, and account balance / ROI calculation."""
        from backend.database import (
            add_manual_cash_transaction,
            delete_cash_transaction,
            get_cash_summary,
            upsert_cash_transactions,
        )
        from scripts.import_trades import parse_csv_cash_transactions

        # 1. Test CSV parsing of Deposits & Withdrawals
        csv_sample = [
            "Statement,Data,Title,Activity Statement",
            "Account Information,Data,Account,U6920617",
            "Account Information,Data,Base Currency,EUR",
            "Deposits & Withdrawals,Header,Currency,Settle Date,Description,Amount",
            'Deposits & Withdrawals,Data,EUR,2023-01-15,"Electronic Funds Transfer",5000.00',
            'Deposits & Withdrawals,Data,EUR,2023-06-20,"Cash Withdrawal",-1000.00',
            "Deposits & Withdrawals,Total,,EUR,,4000.00",
        ]
        parsed_cash = parse_csv_cash_transactions(csv_sample)
        self.assertEqual(len(parsed_cash), 2)
        self.assertEqual(parsed_cash[0]["amount"], 5000.0)
        self.assertEqual(parsed_cash[0]["type"], "DEPOSIT")
        self.assertEqual(parsed_cash[1]["amount"], -1000.0)
        self.assertEqual(parsed_cash[1]["type"], "WITHDRAWAL")

        # Upsert parsed cash
        upsert_cash_transactions(parsed_cash)
        summary = get_cash_summary()
        self.assertEqual(summary["total_deposits"], 5000.0)
        self.assertEqual(summary["total_withdrawals"], 1000.0)
        self.assertEqual(summary["net_cash_flow"], 4000.0)

        # 2. Add manual cash transaction
        manual_record = add_manual_cash_transaction(
            {"type": "DEPOSIT", "amount": 2000.0, "transaction_date": "2023-07-01", "description": "Manual Deposit"}
        )
        self.assertTrue(manual_record["is_manual"])
        summary_after_manual = get_cash_summary()
        self.assertEqual(summary_after_manual["total_deposits"], 7000.0)
        self.assertEqual(summary_after_manual["net_cash_flow"], 6000.0)

        # 3. Add closed trades to test account balance and ROI
        upsert_trades(
            [
                {
                    "ib_exec_id": "TRADE_CASH_1",
                    "symbol": "AAPL",
                    "buy_sell": "SELL",
                    "quantity": 10,
                    "trade_price": 150.0,
                    "ib_commission": 2.0,
                    "realized_pnl": 500.0,
                    "trade_date": "2023-08-01",
                    "open_close_indicator": "C",
                }
            ]
        )

        # Set starting capital
        orig_settings_path = settings_mod.SETTINGS_PATH
        tmp_settings = tempfile.NamedTemporaryFile(suffix=".json", delete=False)
        settings_mod.SETTINGS_PATH = Path(tmp_settings.name)
        tmp_settings.close()
        try:
            update_settings({"starting_capital": 10000.0})

            stats = get_overview_stats()
            self.assertEqual(stats["starting_capital"], 10000.0)
            self.assertEqual(stats["total_deposits"], 7000.0)
            self.assertEqual(stats["total_withdrawals"], 1000.0)
            self.assertEqual(stats["net_cash_flow"], 6000.0)
            self.assertEqual(stats["net_pnl"], 500.0)
            # Account Balance = 10000 + 6000 + 500 = 16500.0
            self.assertEqual(stats["account_balance"], 16500.0)
            # Capital Base = 10000 + 7000 = 17000.0
            # ROI = 500 / 17000 * 100 = 2.94%
            self.assertEqual(stats["roi_pct"], 2.94)

            # 4. Delete manual transaction
            del_success = delete_cash_transaction(manual_record["transaction_id"])
            self.assertTrue(del_success)
            summary_del = get_cash_summary()
            self.assertEqual(summary_del["total_deposits"], 5000.0)
            self.assertEqual(summary_del["net_cash_flow"], 4000.0)
        finally:
            if settings_mod.SETTINGS_PATH.exists():
                try:
                    settings_mod.SETTINGS_PATH.unlink()
                except Exception:
                    pass
            settings_mod.SETTINGS_PATH = orig_settings_path

    def test_api_import_statement(self):
        """Verifies the /api/import/statement endpoint logic parses and records trades and cash txs."""
        try:
            import asyncio
            from backend.main import import_historical_statement

            class MockRequest:
                def __init__(self, body_bytes: bytes):
                    self._body = body_bytes

                async def body(self):
                    return self._body

            csv_content = """Statement,Header,Field Name,Field Value
Statement,Data,BrokerName,Interactive Brokers
Deposits & Withdrawals,Header,Currency,Settle Date,Description,Amount
Deposits & Withdrawals,Data,EUR,2021-01-15,Wire In,5000.00
Deposits & Withdrawals,Data,EUR,,Total,5000.00
Trades,Header,DataDiscriminator,Asset Category,Currency,Symbol,Date/Time,Quantity,T. Price,Proceeds,Comm/Fee,Realized P/L,Code
Trades,Data,Order,Stocks,EUR,SAN,"2021-01-20, 10:00:00",100,3.50,-350.00,-1.00,0.00,O
"""
            mock_req = MockRequest(csv_content.encode("utf-8"))
            result = asyncio.run(import_historical_statement(cast(Any, mock_req)))
            self.assertEqual(result["status"], "success")
            self.assertEqual(result["trades_count"], 1)
            self.assertEqual(result["cash_count"], 1)
        except ModuleNotFoundError:
            # When testing under minimal system python without FastAPI installed
            from scripts.import_trades import parse_csv_cash_transactions, parse_ibkr_activity_statement_csv
            from backend.database import upsert_cash_transactions, upsert_trades

            csv_lines = [
                "Statement,Header,Field Name,Field Value",
                "Statement,Data,BrokerName,Interactive Brokers",
                "Deposits & Withdrawals,Header,Currency,Settle Date,Description,Amount",
                "Deposits & Withdrawals,Data,EUR,2021-01-15,Wire In,5000.00",
                "Deposits & Withdrawals,Data,EUR,,Total,5000.00",
                "Trades,Header,DataDiscriminator,Asset Category,Currency,Symbol,Date/Time,Quantity,T. Price,Proceeds,Comm/Fee,Realized P/L,Code",
                'Trades,Data,Order,Stocks,EUR,SAN,"2021-01-20, 10:00:00",100,3.50,-350.00,-1.00,0.00,O',
            ]
            trades = parse_ibkr_activity_statement_csv(csv_lines)
            cash_txs = parse_csv_cash_transactions(csv_lines)
            count = upsert_trades(trades)
            cash_count = upsert_cash_transactions(cash_txs)
            self.assertEqual(count, 1)
            self.assertEqual(cash_count, 1)

    def test_dynamic_base_currency_and_symbols(self):
        """Verifies get_active_base_currency and get_currency_symbol default to USD and dynamically resolve from imported data."""
        from backend.database import get_active_base_currency, get_currency_symbol, upsert_trades

        # Empty DB defaults to USD and $
        self.assertEqual(get_active_base_currency(), "USD")
        self.assertEqual(get_currency_symbol(), "$")
        self.assertEqual(get_currency_symbol("EUR"), "€")
        self.assertEqual(get_currency_symbol("GBP"), "£")
        self.assertEqual(get_currency_symbol("JPY"), "¥")
        self.assertEqual(get_currency_symbol("CHF"), "CHF")

        # After importing trade with base_currency EUR, active currency updates to EUR
        upsert_trades(
            [
                {
                    "ib_exec_id": "TEST_CURR_1",
                    "symbol": "AAPL",
                    "currency": "USD",
                    "base_currency": "EUR",
                    "quantity": 10.0,
                    "trade_price": 150.0,
                    "trade_date": "2023-01-01",
                    "trade_time": "10:00:00",
                }
            ]
        )
        self.assertEqual(get_active_base_currency(), "EUR")
        self.assertEqual(get_currency_symbol(), "€")

    def test_group_executions_to_trades(self):
        from backend.analytics import group_executions_to_trades, format_trade_duration

        # Test duration formatting
        self.assertEqual(format_trade_duration("10:00:00", "10:05:30"), "5m 30s")
        self.assertEqual(format_trade_duration("10:00:00", "11:05:30"), "1h 05m 30s")
        self.assertEqual(format_trade_duration("10:00:00", "10:00:45"), "45s")

        # Test round-trip trade grouping (Buy 2 QQQ, Sell 1 QQQ, Sell 1 QQQ -> 1 grouped trade)
        executions = [
            {
                "id": 1,
                "symbol": "QQQ 01OCT26 743 C",
                "asset_category": "OPT",
                "currency": "EUR",
                "raw_currency": "USD",
                "buy_sell": "BUY",
                "quantity": 2.0,
                "trade_price": 0.54,
                "ib_commission": 1.20,
                "realized_pnl": 0.0,
                "trade_date": "2026-10-01",
                "trade_time": "11:20:38",
                "open_close_indicator": "O",
            },
            {
                "id": 2,
                "symbol": "QQQ 01OCT26 743 C",
                "asset_category": "OPT",
                "currency": "EUR",
                "raw_currency": "USD",
                "buy_sell": "SELL",
                "quantity": -1.0,
                "trade_price": 0.40,
                "ib_commission": 0.76,
                "realized_pnl": -13.80,
                "trade_date": "2026-10-01",
                "trade_time": "11:23:42",
                "open_close_indicator": "C",
            },
            {
                "id": 3,
                "symbol": "QQQ 01OCT26 743 C",
                "asset_category": "OPT",
                "currency": "EUR",
                "raw_currency": "USD",
                "buy_sell": "SELL",
                "quantity": -1.0,
                "trade_price": 0.51,
                "ib_commission": 0.93,
                "realized_pnl": -4.20,
                "trade_date": "2026-10-01",
                "trade_time": "11:27:52",
                "open_close_indicator": "C",
            },
        ]

        grouped = group_executions_to_trades(executions)
        self.assertEqual(len(grouped), 1)
        trade = grouped[0]
        self.assertEqual(trade["symbol"], "QQQ 01OCT26 743 C")
        self.assertEqual(trade["direction"], "BUY CALL")
        self.assertEqual(trade["status"], "CLOSED")
        self.assertEqual(trade["result"], "LOSS")
        self.assertEqual(trade["quantity"], 2.0)
        self.assertEqual(trade["open_time"], "11:20:38")
        self.assertEqual(trade["close_time"], "11:27:52")
        self.assertEqual(trade["duration"], "7m 14s")
        self.assertAlmostEqual(trade["avg_entry_price"], 0.54, places=2)
        self.assertAlmostEqual(trade["avg_exit_price"], 0.455, places=3)
        self.assertAlmostEqual(trade["gross_pnl"], -15.11, places=2)
        self.assertAlmostEqual(trade["commission"], 2.89, places=2)
        self.assertAlmostEqual(trade["net_pnl"], -18.00, places=2)
        self.assertEqual(len(trade["fills"]), 3)

        # Test Forex / Cash conversion (must be BUY/SELL, never SHORT)
        cash_execs = [
            {
                "id": 10,
                "symbol": "EUR.CAD",
                "asset_category": "CASH",
                "currency": "EUR",
                "raw_currency": "CAD",
                "buy_sell": "SELL",
                "quantity": -150.0,
                "trade_price": 1.48,
                "ib_commission": 1.50,
                "realized_pnl": 0.0,
                "trade_date": "2026-10-01",
                "trade_time": "14:00:00",
                "open_close_indicator": "C",
            }
        ]
        cash_grouped = group_executions_to_trades(cash_execs)
        self.assertEqual(len(cash_grouped), 1)
        self.assertEqual(cash_grouped[0]["direction"], "EXCHANGE")
        self.assertNotEqual(cash_grouped[0]["direction"], "SHORT")
        self.assertNotEqual(cash_grouped[0]["direction"], "SELL")

        # Test Put Option Sell
        put_execs = [
            {
                "id": 20,
                "symbol": "SPY 15DEC26 580 P",
                "asset_category": "OPT",
                "currency": "EUR",
                "raw_currency": "USD",
                "buy_sell": "SELL",
                "quantity": -1.0,
                "trade_price": 2.50,
                "ib_commission": 0.80,
                "realized_pnl": 0.0,
                "trade_date": "2026-10-01",
                "trade_time": "15:30:00",
                "open_close_indicator": "O",
            },
            {
                "id": 21,
                "symbol": "SPY 15DEC26 580 P",
                "asset_category": "OPT",
                "currency": "EUR",
                "raw_currency": "USD",
                "buy_sell": "BUY",
                "quantity": 1.0,
                "trade_price": 1.00,
                "ib_commission": 0.80,
                "realized_pnl": 150.0,
                "trade_date": "2026-10-01",
                "trade_time": "16:00:00",
                "open_close_indicator": "C",
            },
        ]
        put_grouped = group_executions_to_trades(put_execs)
        self.assertEqual(len(put_grouped), 1)
        self.assertEqual(put_grouped[0]["direction"], "SELL PUT")
        self.assertEqual(put_grouped[0]["result"], "WIN")


class TestNormalizationAndDeduplication(unittest.TestCase):
    def setUp(self):
        self.tmp_db = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        self.test_db_path = Path(self.tmp_db.name)
        self.tmp_db.close()

        self.orig_db_path = config.DB_PATH
        config.DB_PATH = self.test_db_path
        database.DB_PATH = self.test_db_path
        init_db()

    def tearDown(self):
        config.DB_PATH = self.orig_db_path
        database.DB_PATH = self.orig_db_path
        if self.test_db_path.exists():
            try:
                self.test_db_path.unlink()
            except Exception:
                pass

    def test_normalize_symbol(self):
        from backend.database import normalize_symbol

        # OCC options format
        self.assertEqual(normalize_symbol("QQQ   261001C00743000", "QQQ 01OCT26 743 C", "OPT"), "QQQ 01OCT26 743 C")
        self.assertEqual(normalize_symbol("SPY   230120C00400000", "", "OPT"), "SPY 20JAN23 400 C")
        self.assertEqual(normalize_symbol("AAPL240119P00150500", "", "OPT"), "AAPL 19JAN24 150.5 P")
        self.assertEqual(normalize_symbol("QQQ 01OCT26 743 C", "", "OPT"), "QQQ 01OCT26 743 C")

        # Equities and Forex
        self.assertEqual(normalize_symbol("NVDA", "", "STK"), "NVDA")
        self.assertEqual(normalize_symbol("EUR.USD", "", "CASH"), "EUR.USD")

    def test_cross_source_deduplication(self):
        """Tests that official Flex executions supersede CSV GEN_* placeholders and prevent duplicate counts."""
        from backend.database import upsert_trades
        from backend.analytics import get_day_trades

        # 1. Insert CSV trade with GEN_ ID
        csv_trade = [
            {
                "ib_exec_id": "GEN_abc123",
                "trade_id": "GEN_abc123",
                "symbol": "QQQ 01OCT26 743 C",
                "description": "",
                "asset_category": "OPT",
                "buy_sell": "SELL",
                "quantity": -1.0,
                "trade_price": 0.51,
                "ib_commission": 0.93,
                "realized_pnl": -4.20,
                "trade_date": "2026-10-01",
                "trade_time": "11:27:52",
                "open_close_indicator": "C",
            }
        ]
        upsert_trades(csv_trade)

        day_trades = get_day_trades("2026-10-01")
        self.assertEqual(len(day_trades), 1)

        # 2. Later, Flex query syncs official execution for the same trade with OCC symbol and real ID
        flex_trade = [
            {
                "ib_exec_id": "6778374621",
                "trade_id": "1600757591",
                "symbol": "QQQ   261001C00743000",
                "description": "QQQ 01OCT26 743 C",
                "asset_category": "OPT",
                "buy_sell": "SELL",
                "quantity": -1.0,
                "trade_price": 0.51,
                "ib_commission": 0.928,
                "realized_pnl": -4.2014,
                "trade_date": "2026-10-01",
                "trade_time": "11:27:52",
                "open_close_indicator": "C",
            }
        ]
        upsert_trades(flex_trade)

        # Verified: No duplicate created, official execution replaces placeholder
        day_trades_after = get_day_trades("2026-10-01")
        self.assertEqual(len(day_trades_after), 1)
        self.assertEqual(day_trades_after[0]["ib_exec_id"], "6778374621")
        self.assertEqual(day_trades_after[0]["symbol"], "QQQ 01OCT26 743 C")

        # 3. If CSV import is re-run with GEN_ ID, it should NOT re-insert duplicate
        upsert_trades(csv_trade)
        day_trades_rerun = get_day_trades("2026-10-01")
        self.assertEqual(len(day_trades_rerun), 1)
        self.assertEqual(day_trades_rerun[0]["ib_exec_id"], "6778374621")

    def test_scheduler_sync_modes(self):
        """Tests is_market_hours and calculate_next_sync_time across different SYNC_MODEs."""
        from datetime import datetime, timezone
        from unittest.mock import patch
        from backend.scheduler import scheduler

        # 1. 'western' mode (07:00 - 21:15 UTC Mon-Fri)
        with patch("backend.scheduler.SYNC_MODE", "western"):
            # Monday at 10:00 UTC (open, 15m interval)
            mon_open = datetime(2026, 10, 5, 10, 0, tzinfo=timezone.utc)
            self.assertTrue(scheduler.is_market_hours(mon_open))
            next_sync = scheduler.calculate_next_sync_time(mon_open)
            self.assertEqual(next_sync, datetime(2026, 10, 5, 10, 15, tzinfo=timezone.utc))

            # Tuesday at 02:00 UTC (overnight closed window, 04:00 CET)
            tue_closed = datetime(2026, 10, 6, 2, 0, tzinfo=timezone.utc)
            self.assertFalse(scheduler.is_market_hours(tue_closed))
            next_open = scheduler.calculate_next_sync_time(tue_closed)
            self.assertEqual(next_open, datetime(2026, 10, 6, 6, 30, tzinfo=timezone.utc))

            # Saturday at 12:00 UTC (weekend closed)
            sat = datetime(2026, 10, 10, 12, 0, tzinfo=timezone.utc)
            self.assertFalse(scheduler.is_market_hours(sat))
            next_open = scheduler.calculate_next_sync_time(sat)
            self.assertEqual(next_open, datetime(2026, 10, 12, 6, 30, tzinfo=timezone.utc))

        # 2. 'global' mode (24/5 Sun 22:00 UTC to Fri 22:00 UTC)
        with patch("backend.scheduler.SYNC_MODE", "global"):
            # Tuesday at 02:00 UTC (open during Asian session, 15m interval)
            tue_asian = datetime(2026, 10, 6, 2, 0, tzinfo=timezone.utc)
            self.assertTrue(scheduler.is_market_hours(tue_asian))
            next_sync = scheduler.calculate_next_sync_time(tue_asian)
            self.assertEqual(next_sync, datetime(2026, 10, 6, 2, 15, tzinfo=timezone.utc))

            # Sunday at 15:00 UTC (weekend closed)
            sun_closed = datetime(2026, 10, 4, 15, 0, tzinfo=timezone.utc)
            self.assertFalse(scheduler.is_market_hours(sun_closed))
            next_open = scheduler.calculate_next_sync_time(sun_closed)
            self.assertEqual(next_open, datetime(2026, 10, 4, 22, 0, tzinfo=timezone.utc))

            # Sunday at 22:30 UTC (opened for week)
            sun_open = datetime(2026, 10, 4, 22, 30, tzinfo=timezone.utc)
            self.assertTrue(scheduler.is_market_hours(sun_open))

            # Friday at 21:50 UTC (near close, candidate 22:05 is past 22:00 close -> Sunday 22:00)
            fri_night = datetime(2026, 10, 9, 21, 50, tzinfo=timezone.utc)
            self.assertTrue(scheduler.is_market_hours(fri_night))
            next_sync = scheduler.calculate_next_sync_time(fri_night)
            self.assertEqual(next_sync, datetime(2026, 10, 11, 22, 0, tzinfo=timezone.utc))

        # 3. 'always' mode (24/7 continuous)
        with patch("backend.scheduler.SYNC_MODE", "always"):
            sat = datetime(2026, 10, 10, 12, 0, tzinfo=timezone.utc)
            self.assertTrue(scheduler.is_market_hours(sat))
            next_sync = scheduler.calculate_next_sync_time(sat)
            self.assertEqual(next_sync, datetime(2026, 10, 10, 12, 15, tzinfo=timezone.utc))

    def test_flex_client_xml_parsers_and_dual_sync(self):
        """Tests IBKRFlexClient XML parsing of both trades and cash transactions."""
        from backend.flex_client import IBKRFlexClient
        from backend.scheduler import scheduler

        sample_xml = """<FlexQueryResponse queryName="Trading Journal" type="AF">
            <FlexStatements count="1">
                <FlexStatement accountId="U123456" fromDate="20261001" toDate="20261007">
                    <AccountInformation accountId="U123456" baseCurrency="EUR" />
                    <Trades>
                        <Trade accountId="U123456" symbol="AAPL" description="APPLE INC" assetCategory="STK"
                               currency="USD" fxRateToBase="0.9" buySell="BUY" quantity="10" tradePrice="150"
                               tradeMoney="1500" proceeds="-1500" ibCommission="-1" fifoPnlRealized="50"
                               dateTime="20261007;143000" tradeID="T_XML_1" ibExecId="EXEC_XML_1" openCloseIndicator="O" orderType="LMT" exchange="NASDAQ" />
                    </Trades>
                    <CashTransactions>
                        <CashTransaction accountId="U123456" currency="EUR" fxRateToBase="1.0" amount="5000.0"
                                         type="Electronic Fund Transfer" dateTime="20261005;090000"
                                         description="Deposit via Wire" transactionID="CASH_XML_1" />
                        <CashTransaction accountId="U123456" currency="EUR" fxRateToBase="1.0" amount="-1.33"
                                         type="Other Fees" dateTime="20261005;120000"
                                         description="H*******72:OPRA NP L1 FOR OCT 2026" transactionID="CASH_XML_OPRA" />
                        <CashTransaction accountId="U123456" currency="EUR" fxRateToBase="1.0" amount="-0.19"
                                         type="Withholding Tax" dateTime="20261001;120000"
                                         description="NVDA CASH DIVIDEND - US TAX" transactionID="CASH_XML_TAX" />
                    </CashTransactions>
                </FlexStatement>
            </FlexStatements>
        </FlexQueryResponse>"""

        client = IBKRFlexClient(token="mock_token", query_id="12345")
        trades = client.parse_trades_xml(sample_xml)
        self.assertEqual(len(trades), 1)
        self.assertEqual(trades[0]["symbol"], "AAPL")
        self.assertEqual(trades[0]["ib_exec_id"], "EXEC_XML_1")
        self.assertAlmostEqual(trades[0]["realized_pnl"], 45.0)  # 50 * 0.9

        cash_txs = client.parse_cash_transactions_xml(sample_xml)
        self.assertEqual(len(cash_txs), 3)
        self.assertEqual(cash_txs[0]["transaction_id"], "CASH_XML_1")
        self.assertEqual(cash_txs[0]["transaction_type"], "TRANSFER")
        self.assertEqual(cash_txs[0]["amount"], 5000.0)

        # Verify OPRA NP L1 subscription
        self.assertEqual(cash_txs[1]["transaction_id"], "CASH_XML_OPRA")
        self.assertEqual(cash_txs[1]["type"], "SUBSCRIPTION")
        self.assertEqual(cash_txs[1]["amount"], -1.33)

        # Verify Withholding Tax
        self.assertEqual(cash_txs[2]["transaction_id"], "CASH_XML_TAX")
        self.assertEqual(cash_txs[2]["type"], "WITHHOLDING TAX")
        self.assertEqual(cash_txs[2]["amount"], -0.19)

        # Test Trade Confirmation XML parsing (intraday fills format)
        trade_confirm_xml = """<FlexQueryResponse>
            <FlexStatements>
                <FlexStatement>
                    <TradeConfirms>
                        <TradeConfirm accountId="U6920617" symbol="QQQ 07OCT26 758 C" description="QQQ 07OCT26 758 C"
                                      assetCategory="OPT" currency="USD" fxRateToBase="0.92"
                                      buySell="BUY" quantity="3" price="0.39" proceeds="-117.0"
                                      commission="1.65" dateTime="20261007;102507"
                                      transactionID="CONFIRM_1" orderType="LMT" exchange="SAPPHIRE" />
                        <TradeConfirm accountId="U6920617" symbol="QQQ 07OCT26 758 C" description="QQQ 07OCT26 758 C"
                                      assetCategory="OPT" currency="USD" fxRateToBase="0.92"
                                      buySell="SELL" quantity="-3" price="0.34" proceeds="102.0"
                                      commission="1.65" dateTime="20261007;104246"
                                      transactionID="CONFIRM_2" orderType="LMT" exchange="AMEX" />
                    </TradeConfirms>
                </FlexStatement>
            </FlexStatements>
        </FlexQueryResponse>"""

        tc_trades = client.parse_trades_xml(trade_confirm_xml)
        self.assertEqual(len(tc_trades), 2)
        self.assertEqual(tc_trades[0]["symbol"], "QQQ 07OCT26 758 C")
        self.assertEqual(tc_trades[0]["trade_price"], 0.39)
        self.assertEqual(tc_trades[0]["proceeds"], -117.0)
        self.assertAlmostEqual(tc_trades[0]["ib_commission"], 1.65 * 0.92, places=2)

        # Test group_executions_to_trades calculates round-trip gross PnL correctly
        from backend.analytics import group_executions_to_trades

        grouped = group_executions_to_trades(tc_trades)
        self.assertEqual(len(grouped), 1)
        self.assertEqual(grouped[0]["status"], "CLOSED")
        self.assertEqual(grouped[0]["direction"], "BUY CALL")
        # Entry: 3 * 0.39 * 100 = $117; Exit: 3 * 0.34 * 100 = $102; Raw PnL = -$15
        self.assertEqual(grouped[0]["raw_gross_pnl"], -15.0)
        self.assertAlmostEqual(grouped[0]["gross_pnl"], -15.0 * 0.92, places=2)

        # Test daily consolidation time calculation
        ref_morning = datetime(2026, 10, 7, 4, 0, tzinfo=timezone.utc)
        next_daily = scheduler.calculate_next_daily_sync_time(ref_morning)
        self.assertEqual(next_daily, datetime(2026, 10, 7, 6, 0, tzinfo=timezone.utc))

        ref_afternoon = datetime(2026, 10, 7, 8, 0, tzinfo=timezone.utc)
        next_daily_after = scheduler.calculate_next_daily_sync_time(ref_afternoon)
        self.assertEqual(next_daily_after, datetime(2026, 10, 8, 6, 0, tzinfo=timezone.utc))

    def test_zero_quantity_and_grouped_statistics_consistency(self):
        """Verifies zero quantity ghost trades are ignored and statistics are consistent between overview and detailed."""
        trades = [
            # Ghost trade with zero quantity (e.g. from non-trade section header or placeholder)
            {
                "ib_exec_id": "GHOST_1",
                "trade_id": "GHOST_1",
                "account_id": "U123",
                "symbol": "GHOST",
                "asset_category": "STK",
                "currency": "EUR",
                "buy_sell": "SELL",
                "quantity": 0.0,
                "trade_price": 0.0,
                "ib_commission": 0.0,
                "realized_pnl": 0.0,
                "trade_date": "2026-10-08",
                "trade_time": "",
                "open_close_indicator": "O",
            },
            # Real Trade 1: AAPL Buy 10, Sell 10 (Win)
            {
                "ib_exec_id": "EXEC_1",
                "trade_id": "T1",
                "account_id": "U123",
                "symbol": "AAPL",
                "asset_category": "STK",
                "currency": "EUR",
                "buy_sell": "BUY",
                "quantity": 10.0,
                "trade_price": 100.0,
                "ib_commission": 1.0,
                "realized_pnl": 0.0,
                "trade_date": "2026-10-01",
                "trade_time": "10:00:00",
                "open_close_indicator": "O",
            },
            {
                "ib_exec_id": "EXEC_2",
                "trade_id": "T2",
                "account_id": "U123",
                "symbol": "AAPL",
                "asset_category": "STK",
                "currency": "EUR",
                "buy_sell": "SELL",
                "quantity": 10.0,
                "trade_price": 110.0,
                "ib_commission": 1.0,
                "realized_pnl": 100.0,
                "trade_date": "2026-10-01",
                "trade_time": "11:00:00",
                "open_close_indicator": "C",
            },
            # Real Trade 2: TSLA Buy 5, Sell 5 (Loss)
            {
                "ib_exec_id": "EXEC_3",
                "trade_id": "T3",
                "account_id": "U123",
                "symbol": "TSLA",
                "asset_category": "STK",
                "currency": "EUR",
                "buy_sell": "BUY",
                "quantity": 5.0,
                "trade_price": 200.0,
                "ib_commission": 1.0,
                "realized_pnl": 0.0,
                "trade_date": "2026-10-02",
                "trade_time": "14:00:00",
                "open_close_indicator": "O",
            },
            {
                "ib_exec_id": "EXEC_4",
                "trade_id": "T4",
                "account_id": "U123",
                "symbol": "TSLA",
                "asset_category": "STK",
                "currency": "EUR",
                "buy_sell": "SELL",
                "quantity": 5.0,
                "trade_price": 190.0,
                "ib_commission": 1.0,
                "realized_pnl": -50.0,
                "trade_date": "2026-10-02",
                "trade_time": "15:00:00",
                "open_close_indicator": "C",
            },
        ]
        upsert_trades(trades)

        overview = get_overview_stats()
        self.assertEqual(overview["total_trades"], 2)
        self.assertEqual(overview["winning_trades"], 1)
        self.assertEqual(overview["losing_trades"], 1)
        self.assertEqual(overview["breakeven_trades"], 0)
        self.assertEqual(overview["win_rate"], 50.0)
        # Net PnL: Realized PnL (100 - 50 = 50.0)
        self.assertEqual(overview["net_pnl"], 50.0)

        detailed = get_detailed_stats()
        self.assertEqual(detailed["overview"]["total_trades"], 2)
        self.assertEqual(detailed["overview"]["net_pnl"], 50.0)
        # Verify equity curve cumulative PnL matches overview Net PnL
        self.assertEqual(detailed["equity_curve"][-1]["cumulative_pnl"], 50.0)
        # Verify evolution cumulative PnL matches overview Net PnL
        self.assertEqual(detailed["metric_evolution"]["day"][-1]["cumulative_pnl"], 50.0)

    def test_open_positions_and_unrealized_pnl_in_db(self):
        """Tests that open positions and unrealized PnL are saved to and queried from SQLite."""
        from backend.database import get_latest_unrealized_pnl, get_open_positions, upsert_open_positions

        positions = [
            {
                "account_id": "U12345",
                "symbol": "RKLB",
                "description": "ROCKET LAB USA INC",
                "asset_category": "STK",
                "currency": "USD",
                "quantity": 10.0,
                "cost_price": 14.65,
                "cost_basis": 146.50,
                "close_price": 25.47,
                "position_value": 254.70,
                "unrealized_pnl": 108.20,
                "raw_unrealized_pnl": 108.20,
                "report_date": "2026-10-08",
            },
            {
                "account_id": "U12345",
                "symbol": "ELAB",
                "description": "ELEVATION ONCOLOGY",
                "asset_category": "STK",
                "currency": "USD",
                "quantity": 20.0,
                "cost_price": 5.0,
                "cost_basis": 100.0,
                "close_price": 2.0,
                "position_value": 40.0,
                "unrealized_pnl": -60.0,
                "raw_unrealized_pnl": -60.0,
                "report_date": "2026-10-08",
            },
        ]

        count = upsert_open_positions(positions)
        self.assertEqual(count, 2)

        saved = get_open_positions()
        self.assertEqual(len(saved), 2)
        symbols = [p["symbol"] for p in saved]
        self.assertIn("RKLB", symbols)
        self.assertIn("ELAB", symbols)

        total_unrealized = get_latest_unrealized_pnl()
        self.assertEqual(total_unrealized, 48.20)

        # Verify overview stats includes unrealized PnL from SQLite for current periods
        overview = get_overview_stats()
        self.assertEqual(overview["unrealized_pnl"], 48.20)

        # Verify historical date filter excludes current open positions
        overview_hist = get_overview_stats("2024-01-01", "2024-12-31")
        self.assertEqual(overview_hist["unrealized_pnl"], 0.0)

        # Test trade reconciliation removes closed position
        closing_trades = [
            {
                "ib_exec_id": "EXEC_CLOSE_ELAB",
                "trade_id": "T_CLOSE_1",
                "symbol": "ELAB",
                "description": "ELEVATION ONCOLOGY",
                "asset_category": "STK",
                "buy_sell": "SELL",
                "quantity": -20.0,
                "trade_price": 3.0,
                "ib_commission": 1.0,
                "realized_pnl": -40.0,
                "trade_date": "2026-10-09",
                "trade_time": "10:00:00",
                "trade_date_time": "2026-10-09 10:00:00",
                "open_close_indicator": "C",
            }
        ]
        upsert_trades(closing_trades)
        from backend.database import clear_all_open_positions, reconcile_open_positions_with_trades
        reconciled = reconcile_open_positions_with_trades()
        self.assertEqual(reconciled, 1)

        remaining = get_open_positions()
        self.assertEqual(len(remaining), 1)
        self.assertEqual(remaining[0]["symbol"], "RKLB")

        # Test clear_all_open_positions
        cleared = clear_all_open_positions()
        self.assertEqual(cleared, 1)
        self.assertEqual(len(get_open_positions()), 0)
        self.assertEqual(get_latest_unrealized_pnl(), 0.0)

    def test_classify_ibkr_error_503(self):
        from backend.scheduler import classify_ibkr_error
        res_503 = classify_ibkr_error("RuntimeError: IBKR SendRequest HTTP error: 503 - Service Unavailable")
        self.assertEqual(res_503["error_code"], "ERR_IBKR_SERVICE_UNAVAILABLE")
        self.assertIn("503", res_503["message"])

        res_502 = classify_ibkr_error("RuntimeError: IBKR SendRequest HTTP error: 502 - Bad Gateway")
        self.assertEqual(res_502["error_code"], "ERR_IBKR_BAD_GATEWAY")

    def test_trade_confirmation_and_activity_statement_deduplication(self):
        """
        Tests that when Trade Confirmation Flex Query and Activity Statement
        import the same executions (differing in ib_exec_id, codes O vs O;P, and 0 PnL vs settled PnL),
        duplicates are deduplicated and the settled record is preserved.
        """
        # 1. Intraday Trade Confirmation import (4 fills: 2 buys, 2 sells)
        trade_confirm_fills = [
            {
                "ib_exec_id": "CONFIRM_TC_1",
                "trade_id": "TX_SPY_1",
                "symbol": "SPY 27OCT26 770 C",
                "description": "SPY 27OCT26 770 C",
                "asset_category": "OPT",
                "buy_sell": "BUY",
                "quantity": 1.0,
                "trade_price": 0.43,
                "ib_commission": 0.94,
                "realized_pnl": 0.0,
                "trade_date": "2026-10-27",
                "trade_time": "18:11:41",
                "open_close_indicator": "O",
            },
            {
                "ib_exec_id": "CONFIRM_TC_2",
                "trade_id": "TX_SPY_2",
                "symbol": "SPY 27OCT26 770 C",
                "description": "SPY 27OCT26 770 C",
                "asset_category": "OPT",
                "buy_sell": "BUY",
                "quantity": 1.0,
                "trade_price": 0.43,
                "ib_commission": 0.30,
                "realized_pnl": 0.0,
                "trade_date": "2026-10-27",
                "trade_time": "18:11:44",
                "open_close_indicator": "O",
            },
            {
                "ib_exec_id": "CONFIRM_TC_3",
                "trade_id": "TX_SPY_3",
                "symbol": "SPY 27OCT26 770 C",
                "description": "SPY 27OCT26 770 C",
                "asset_category": "OPT",
                "buy_sell": "SELL",
                "quantity": -1.0,
                "trade_price": 0.47,
                "ib_commission": 0.77,
                "realized_pnl": 0.0,
                "trade_date": "2026-10-27",
                "trade_time": "18:12:37",
                "open_close_indicator": "C",
            },
            {
                "ib_exec_id": "CONFIRM_TC_4",
                "trade_id": "TX_SPY_4",
                "symbol": "SPY 27OCT26 770 C",
                "description": "SPY 27OCT26 770 C",
                "asset_category": "OPT",
                "buy_sell": "SELL",
                "quantity": -1.0,
                "trade_price": 0.45,
                "ib_commission": 0.94,
                "realized_pnl": 0.0,
                "trade_date": "2026-10-27",
                "trade_time": "18:13:26",
                "open_close_indicator": "C",
            },
        ]
        upsert_trades(trade_confirm_fills)

        from backend.analytics import get_day_trades
        day_trades = get_day_trades("2026-10-27")
        self.assertEqual(len(day_trades), 4)

        # 2. Activity Statement arrives (has official exec_id, code O;P, and settled realized_pnl)
        activity_fills = [
            {
                "ib_exec_id": "0001a4e2.66fd1e00.01.01",
                "trade_id": "TX_SPY_1",
                "symbol": "SPY 27OCT26 770 C",
                "description": "SPY 27OCT26 770 C",
                "asset_category": "OPT",
                "buy_sell": "BUY",
                "quantity": 1.0,
                "trade_price": 0.43,
                "ib_commission": 1.05,
                "realized_pnl": 0.0,
                "trade_date": "2026-10-27",
                "trade_time": "18:11:41",
                "open_close_indicator": "O;P",
            },
            {
                "ib_exec_id": "0001a4e2.66fd1e00.01.02",
                "trade_id": "TX_SPY_2",
                "symbol": "SPY 27OCT26 770 C",
                "description": "SPY 27OCT26 770 C",
                "asset_category": "OPT",
                "buy_sell": "BUY",
                "quantity": 1.0,
                "trade_price": 0.43,
                "ib_commission": 0.33,
                "realized_pnl": 0.0,
                "trade_date": "2026-10-27",
                "trade_time": "18:11:44",
                "open_close_indicator": "O;P",
            },
            {
                "ib_exec_id": "0001a4e2.66fd1e00.01.03",
                "trade_id": "TX_SPY_3",
                "symbol": "SPY 27OCT26 770 C",
                "description": "SPY 27OCT26 770 C",
                "asset_category": "OPT",
                "buy_sell": "SELL",
                "quantity": -1.0,
                "trade_price": 0.47,
                "ib_commission": 0.86,
                "realized_pnl": 1.88,
                "trade_date": "2026-10-27",
                "trade_time": "18:12:37",
                "open_close_indicator": "C",
            },
            {
                "ib_exec_id": "0001a4e2.66fd1e00.01.04",
                "trade_id": "TX_SPY_4",
                "symbol": "SPY 27OCT26 770 C",
                "description": "SPY 27OCT26 770 C",
                "asset_category": "OPT",
                "buy_sell": "SELL",
                "quantity": -1.0,
                "trade_price": 0.45,
                "ib_commission": 1.05,
                "realized_pnl": 0.56,
                "trade_date": "2026-10-27",
                "trade_time": "18:13:26",
                "open_close_indicator": "C",
            },
        ]
        upsert_trades(activity_fills)

        # Verified: Count remains exactly 4 (NOT duplicated to 8)
        day_trades_after = get_day_trades("2026-10-27")
        self.assertEqual(len(day_trades_after), 4)

        # Verified: Settled records with official codes and PnL are preserved
        exec_ids = [t["ib_exec_id"] for t in day_trades_after]
        self.assertIn("0001a4e2.66fd1e00.01.01", exec_ids)
        self.assertIn("0001a4e2.66fd1e00.01.03", exec_ids)

        # Re-running trade confirm sync does NOT re-duplicate
        upsert_trades(trade_confirm_fills)
        day_trades_final = get_day_trades("2026-10-27")
        self.assertEqual(len(day_trades_final), 4)

    def test_trade_confirmation_numeric_ids_deduplication(self):
        """
        Tests that when Trade Confirmation Flex Query uses 10-digit transaction IDs (e.g. 1641xxxxxx)
        and Activity Statement uses 10-digit execution IDs (e.g. 6976xxxxxx),
        duplicates with identical physical execution fill are recognized and superseded by the official records.
        """
        from backend.analytics import get_day_trades

        intraday_tc_fills = [
            {
                "ib_exec_id": "1641199655",
                "trade_id": "1641199655",
                "symbol": "SPY 03NOV26 759 C",
                "description": "SPY 03NOV26 759 C",
                "asset_category": "OPT",
                "buy_sell": "BUY",
                "quantity": 1.0,
                "trade_price": 0.51,
                "ib_commission": 0.86,
                "realized_pnl": 0.0,
                "trade_date": "2026-11-03",
                "trade_time": "10:43:58",
                "open_close_indicator": "O",
            },
            {
                "ib_exec_id": "1641201713",
                "trade_id": "1641201713",
                "symbol": "SPY 03NOV26 759 C",
                "description": "SPY 03NOV26 759 C",
                "asset_category": "OPT",
                "buy_sell": "SELL",
                "quantity": -1.0,
                "trade_price": 0.42,
                "ib_commission": 0.86,
                "realized_pnl": -10.72,
                "trade_date": "2026-11-03",
                "trade_time": "10:44:45",
                "open_close_indicator": "C",
            },
        ]
        upsert_trades(intraday_tc_fills)
        self.assertEqual(len(get_day_trades("2026-11-03")), 2)

        # Activity Statement arrives later with official execution IDs:
        activity_eod_fills = [
            {
                "ib_exec_id": "6976452818",
                "trade_id": "6976452818",
                "symbol": "SPY 03NOV26 759 C",
                "description": "SPY 03NOV26 759 C",
                "asset_category": "OPT",
                "buy_sell": "BUY",
                "quantity": 1.0,
                "trade_price": 0.51,
                "ib_commission": 0.77,
                "realized_pnl": 0.0,
                "trade_date": "2026-11-03",
                "trade_time": "10:43:58",
                "open_close_indicator": "O;P",
            },
            {
                "ib_exec_id": "6976454876",
                "trade_id": "6976454876",
                "symbol": "SPY 03NOV26 759 C",
                "description": "SPY 03NOV26 759 C",
                "asset_category": "OPT",
                "buy_sell": "SELL",
                "quantity": -1.0,
                "trade_price": 0.42,
                "ib_commission": 0.77,
                "realized_pnl": -9.57,
                "trade_date": "2026-11-03",
                "trade_time": "10:44:45",
                "open_close_indicator": "C",
            },
        ]
        upsert_trades(activity_eod_fills)

        # Count remains 2 (not duplicated to 4)
        trades_after = get_day_trades("2026-11-03")
        self.assertEqual(len(trades_after), 2)
        exec_ids = [t["ib_exec_id"] for t in trades_after]
        self.assertIn("6976452818", exec_ids)
        self.assertIn("6976454876", exec_ids)
        self.assertNotIn("1641199655", exec_ids)
        self.assertNotIn("1641201713", exec_ids)

    def test_calendar_net_pnl_with_unsettled_intraday_trades(self):
        """
        Tests that month and year calendars calculate Net P&L even when trades
        were imported via intraday Trade Confirmation and have realized_pnl == 0.0.
        """
        intraday_trades = [
            {
                "ib_exec_id": "TC_QQQ_B",
                "trade_id": "TC_QQQ_B",
                "symbol": "QQQ 26OCT26 712 P",
                "description": "QQQ 26OCT26 712 P",
                "asset_category": "OPT",
                "buy_sell": "BUY",
                "quantity": 1.0,
                "trade_price": 0.30,
                "ib_commission": 0.92,
                "realized_pnl": 0.0,
                "trade_date": "2026-10-26",
                "trade_time": "19:28:01",
                "open_close_indicator": "O",
            },
            {
                "ib_exec_id": "TC_QQQ_S",
                "trade_id": "TC_QQQ_S",
                "symbol": "QQQ 26OCT26 712 P",
                "description": "QQQ 26OCT26 712 P",
                "asset_category": "OPT",
                "buy_sell": "SELL",
                "quantity": -1.0,
                "trade_price": 0.21,
                "ib_commission": 0.77,
                "realized_pnl": 0.0,
                "trade_date": "2026-10-26",
                "trade_time": "19:30:40",
                "open_close_indicator": "C",
            },
        ]
        upsert_trades(intraday_trades)

        month_cal = get_month_calendar(2026, 10)
        day_26 = month_cal["daily_map"].get("2026-10-26")
        self.assertIsNotNone(day_26)
        self.assertEqual(day_26["count"], 1)
        # Entry: 0.30 * 100 = 30. Exit: 0.21 * 100 = 21. Raw Gross = -9.00
        # Commissions: 0.92 + 0.77 = 1.69. Net PnL = -9.00 - 1.69 = -10.69
        self.assertAlmostEqual(day_26["pnl"], -10.69, places=2)
        self.assertAlmostEqual(month_cal["total_net_pnl"], -10.69, places=2)

    def test_closing_fill_gross_pnl_includes_entry_commission(self):
        """
        Tests that when IBKR provides settled realized_pnl (which is net of both
        opening and closing commissions), group_executions_to_trades computes
        _gross_pnl on the closing fill including both opening and closing fees.
        """
        from backend.analytics import get_day_trades, group_executions_to_trades

        trades = [
            {
                "ib_exec_id": "SPY_OPEN_1",
                "trade_id": "SPY_OPEN_1",
                "symbol": "SPY 04DEC26 724 P",
                "description": "SPY 04DEC26 724 P",
                "asset_category": "OPT",
                "buy_sell": "BUY",
                "quantity": 1.0,
                "trade_price": 0.31,
                "ib_commission": 1.02,
                "realized_pnl": 0.0,
                "trade_date": "2026-12-04",
                "trade_time": "15:22:14",
                "open_close_indicator": "O",
            },
            {
                "ib_exec_id": "SPY_CLOSE_2",
                "trade_id": "SPY_CLOSE_2",
                "symbol": "SPY 04DEC26 724 P",
                "description": "SPY 04DEC26 724 P",
                "asset_category": "OPT",
                "buy_sell": "SELL",
                "quantity": -1.0,
                "trade_price": 0.41,
                "ib_commission": 0.66,
                "realized_pnl": 8.32,
                "trade_date": "2026-12-04",
                "trade_time": "15:30:30",
                "open_close_indicator": "C",
            },
        ]
        upsert_trades(trades)

        day_trades = get_day_trades("2026-12-04")
        grouped = group_executions_to_trades(day_trades)

        self.assertEqual(len(grouped), 1)
        g = grouped[0]
        self.assertAlmostEqual(g["net_pnl"], 8.32, places=2)
        self.assertAlmostEqual(g["commission"], 1.68, places=2)
        self.assertAlmostEqual(g["gross_pnl"], 10.00, places=2)

        closing_fill = next(f for f in day_trades if f["ib_exec_id"] == "SPY_CLOSE_2")
        self.assertAlmostEqual(closing_fill["_gross_pnl"], 10.00, places=2)

    def test_classify_ibkr_error_1025(self):
        from backend.scheduler import classify_ibkr_error
        res = classify_ibkr_error("RuntimeError: IBKR Flex Error 1025: Too many failed attempts. Please review your configuration.")
        self.assertEqual(res["error_code"], "ERR_IBKR_TOO_MANY_FAILURES")
        self.assertEqual(res["error_params"], {"code": 1025})
        self.assertIn("1025", res["message"])

    def test_scheduler_failure_advances_next_sync_time_with_backoff(self):
        import asyncio
        from datetime import datetime, timedelta, timezone
        from unittest.mock import AsyncMock, patch
        from backend.scheduler import SyncScheduler

        scheduler = SyncScheduler()
        past_time = datetime.now(timezone.utc) - timedelta(minutes=5)
        scheduler.next_sync_time = past_time

        with patch("backend.scheduler.is_ibkr_configured", return_value=True), \
             patch("backend.scheduler.IBKR_TRADE_QUERY_ID", "1664448"), \
             patch("backend.scheduler.IBKR_ACTIVITY_QUERY_ID", ""), \
             patch("backend.scheduler.IBKRFlexClient") as mock_client_cls:
            mock_client = mock_client_cls.return_value
            mock_client.fetch_statement_xml = AsyncMock(
                side_effect=RuntimeError("IBKR Flex Error 1025: Too many failed attempts. Please review your configuration.")
            )
            result = asyncio.run(scheduler.execute_sync(sync_type="scheduled"))

        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["error_code"], "ERR_IBKR_TOO_MANY_FAILURES")
        self.assertEqual(scheduler.consecutive_failures, 1)
        self.assertIsNotNone(scheduler.next_sync_time)
        # Should schedule at least ~60 minutes in the future so it never loops every 30s
        self.assertGreater(
            scheduler.next_sync_time,
            datetime.now(timezone.utc) + timedelta(minutes=59),
        )
        # Manual sync cooldown should also block for ~60 minutes on 1025
        self.assertGreater(scheduler.get_cooldown_remaining_seconds(), 3500)

        # Generic failure should still apply standard cooldown (default 300s)
        with patch("backend.scheduler.is_ibkr_configured", return_value=True), \
             patch("backend.scheduler.IBKR_TRADE_QUERY_ID", "1664448"), \
             patch("backend.scheduler.IBKR_ACTIVITY_QUERY_ID", ""), \
             patch("backend.scheduler.IBKRFlexClient") as mock_client_cls:
            mock_client = mock_client_cls.return_value
            mock_client.fetch_statement_xml = AsyncMock(side_effect=RuntimeError("IBKR request timed out"))
            res_timeout = asyncio.run(scheduler.execute_sync(sync_type="manual"))

        self.assertEqual(res_timeout["error_code"], "ERR_IBKR_TIMEOUT")
        cooldown_timeout = scheduler.get_cooldown_remaining_seconds()
        self.assertGreater(cooldown_timeout, 0)
        self.assertLessEqual(cooldown_timeout, 300)

    def test_scheduler_partial_success_with_1025_keeps_backoff_and_cooldown(self):
        import asyncio
        from datetime import datetime, timedelta, timezone
        from unittest.mock import AsyncMock, patch
        from backend.scheduler import SyncScheduler

        scheduler = SyncScheduler()

        async def fake_fetch(query_id=None):
            if query_id == "1664448":
                raise RuntimeError("IBKR Flex Error 1025: Too many failed attempts. Please review your configuration.")
            return "<FlexQueryResponse></FlexQueryResponse>"

        with patch("backend.scheduler.is_ibkr_configured", return_value=True), \
             patch("backend.scheduler.IBKR_TRADE_QUERY_ID", "1664448"), \
             patch("backend.scheduler.IBKR_ACTIVITY_QUERY_ID", "1661343"), \
             patch("backend.scheduler.IBKRFlexClient") as mock_client_cls:
            mock_client = mock_client_cls.return_value
            mock_client.fetch_statement_xml = AsyncMock(side_effect=fake_fetch)
            mock_client.parse_trades_xml.return_value = []
            mock_client.parse_cash_transactions_xml.return_value = []
            mock_client.parse_open_positions_xml.return_value = None
            result = asyncio.run(scheduler.execute_sync(sync_type="manual"))

        self.assertEqual(result["status"], "partial_success")
        self.assertEqual(scheduler.last_error_code, "ERR_IBKR_TOO_MANY_FAILURES")
        self.assertGreater(scheduler.get_cooldown_remaining_seconds(), 3500)
        self.assertGreater(
            scheduler.next_sync_time,
            datetime.now(timezone.utc) + timedelta(minutes=59),
        )


if __name__ == "__main__":
    unittest.main()
