#!/usr/bin/env python3
# -*- coding: utf-8 -*-

import sys
from datetime import datetime
from pathlib import Path

import pandas as pd

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from core.logger import get_logger
from exchange_layer.binance_exchange import BinanceExchange
from exchange_layer.models import Order, OrderSide, OrderStatus, OrderType
from trade_module.trade_engine import Position, TradeEngine


class FakeLocalOrderManager:
    def create_order(self, order):
        return True

    def update_order_status(self, order_id, status, **kwargs):
        return True


class FakeBinanceClient:
    def __init__(self):
        self.base_url = 'https://testnet.binancefuture.com'
        self.last_params = None

    def exchange_info(self):
        return {
            'symbols': [
                {
                    'symbol': 'BTCUSD_PERP',
                    'pricePrecision': 1,
                    'quantityPrecision': 0,
                    'filters': [
                        {
                            'filterType': 'PRICE_FILTER',
                            'minPrice': '2099',
                            'maxPrice': '2868731.9',
                            'tickSize': '0.1',
                        },
                        {
                            'filterType': 'LOT_SIZE',
                            'minQty': '1',
                            'maxQty': '1000000',
                            'stepSize': '1',
                        },
                        {
                            'filterType': 'MARKET_LOT_SIZE',
                            'minQty': '1',
                            'maxQty': '30000',
                            'stepSize': '1',
                        },
                    ],
                }
            ]
        }

    def new_order(self, **params):
        self.last_params = params
        return {
            'orderId': 4321,
            'clientOrderId': 'sl-close-all',
            'symbol': params['symbol'],
            'side': params['side'],
            'type': params['type'],
            'status': 'NEW',
            'price': '0',
            'origQty': '0',
            'executedQty': '0',
            'avgPrice': '0',
            'stopPrice': str(params.get('stopPrice', 0)),
            'time': int(datetime(2026, 4, 11, 8, 0, 0).timestamp() * 1000),
        }


class FakeRemoteStopExchange:
    connected = True

    def __init__(self):
        self.calls = []

    def place_order(self, **kwargs):
        self.calls.append(kwargs)
        return Order(
            order_id='sl-remote-1',
            client_order_id='stop-order',
            symbol=kwargs['symbol'],
            side=OrderSide(kwargs['side']),
            type=OrderType(kwargs['order_type']),
            status=OrderStatus.NEW,
            price=0.0,
            quantity=0.0,
            stop_price=kwargs['stop_price'],
        )


class FakeSyncExchange:
    connected = True

    def get_position(self, symbol):
        return None

    def get_order(self, symbol, order_id):
        return Order(
            order_id=order_id,
            client_order_id='sl-close-all',
            symbol=symbol,
            side=OrderSide.SELL,
            type=OrderType.STOP_MARKET,
            status=OrderStatus.FILLED,
            price=0.0,
            quantity=0.0,
            avg_price=95.5,
            stop_price=98.0,
        )


class FakeDiscoveredStopExchange:
    connected = True

    def __init__(self):
        self.stop_order_id = 'sl-discovered-1'

    def get_open_orders(self, symbol):
        return [
            Order(
                order_id=self.stop_order_id,
                client_order_id='sl-close-all',
                symbol=symbol,
                side=OrderSide.BUY,
                type=OrderType.STOP_MARKET,
                status=OrderStatus.NEW,
                price=0.0,
                quantity=0.0,
                stop_price=102.0,
            )
        ]

    def get_position(self, symbol):
        return None

    def get_order(self, symbol, order_id):
        return Order(
            order_id=order_id,
            client_order_id='sl-close-all',
            symbol=symbol,
            side=OrderSide.BUY,
            type=OrderType.STOP_MARKET,
            status=OrderStatus.FILLED,
            price=0.0,
            quantity=0.0,
            avg_price=102.5,
            stop_price=102.0,
        )


def make_position():
    return Position(
        id='pos-1',
        side='long',
        entry_price=100.0,
        entry_time=pd.Timestamp('2026-04-11 08:00:00'),
        contracts=3,
        entry_contracts=3,
        contract_size_btc=1.0,
        trace_id='trace-1',
    )


def make_engine(exchange):
    engine = TradeEngine.__new__(TradeEngine)
    engine.logger = get_logger('tests.remote_stop_loss')
    engine.exchange = exchange
    engine.positions = []
    engine.trades = []
    engine.logs = []
    engine.display_asset = 'BTC'
    engine.realized_pnl = 1.0
    engine.cached_total_balance = 1.0
    engine.locked_capital = 0.0
    engine.stoploss_time = None
    engine.stoploss_side = None
    engine.order_sync_interval = 120
    engine.order_sync_log_limit = 5
    engine.last_order_sync = None
    return engine


def test_place_initial_stop_loss_order_uses_mark_price_close_position():
    engine = make_engine(FakeRemoteStopExchange())
    pos = make_position()
    ts = pd.Timestamp('2026-04-11 08:01:00')

    placed = TradeEngine._place_initial_stop_loss_order(engine, pos, ts)

    assert placed is True
    assert len(engine.exchange.calls) == 1

    call = engine.exchange.calls[0]
    assert call['side'] == 'SELL'
    assert call['order_type'] == 'STOP_MARKET'
    assert call['stop_price'] == 98.0
    assert call['workingType'] == 'MARK_PRICE'
    assert call['closePosition'] is True
    assert pos.sl_order_id == 'sl-remote-1'
    assert pos.sl_order_attempts == 1
    assert pos.sl_order_last_time == ts


def test_binance_stop_market_close_position_uses_expected_params():
    exchange = BinanceExchange(api_key='key', api_secret='secret', testnet=True)
    exchange.client = FakeBinanceClient()
    exchange.local_order_manager = FakeLocalOrderManager()
    exchange.hedge_mode = True

    order = exchange.place_order(
        symbol='BTCUSD_PERP',
        side='SELL',
        order_type='STOP_MARKET',
        quantity=3.0,
        stop_price=98.0,
        business_order_type='SL',
        closePosition=True,
        workingType='MARK_PRICE',
    )

    params = exchange.client.last_params

    assert order.status == OrderStatus.NEW
    assert params['type'] == 'STOP_MARKET'
    assert params['closePosition'] is True
    assert params['workingType'] == 'MARK_PRICE'
    assert params['positionSide'] == 'LONG'
    assert params['stopPrice'] == '98.0'
    assert 'quantity' not in params
    assert 'timeInForce' not in params
    assert 'reduceOnly' not in params


def test_binance_stop_market_sends_integral_contract_quantity_without_decimal():
    exchange = BinanceExchange(api_key='key', api_secret='secret', testnet=True)
    exchange.client = FakeBinanceClient()
    exchange.local_order_manager = FakeLocalOrderManager()

    exchange.place_order(
        symbol='BTCUSD_PERP',
        side='BUY',
        order_type='STOP_MARKET',
        quantity=37.0,
        stop_price=105.0,
        business_order_type='SL',
        reduceOnly=True,
    )

    params = exchange.client.last_params

    assert params['quantity'] == 37
    assert type(params['quantity']) is int


def test_binance_stop_market_formats_quantity_and_stop_price_to_symbol_filters():
    exchange = BinanceExchange(api_key='key', api_secret='secret', testnet=True)
    exchange.client = FakeBinanceClient()
    exchange.local_order_manager = FakeLocalOrderManager()

    exchange.place_order(
        symbol='BTCUSD_PERP',
        side='BUY',
        order_type='STOP_MARKET',
        quantity=33.0,
        stop_price=98.123456789,
        business_order_type='SL',
        reduceOnly=True,
    )

    params = exchange.client.last_params

    assert params['quantity'] == 33
    assert type(params['quantity']) is int
    assert params['stopPrice'] == '98.1'


def test_sync_positions_reconciles_filled_remote_stop_loss():
    engine = make_engine(FakeSyncExchange())
    pos = make_position()
    pos.sl_order_id = 'sl-remote-1'
    engine.positions = [pos]

    captured = {}

    def fake_poll(order_id, fallback_price):
        captured['poll'] = (order_id, fallback_price)
        return 95.5

    def fake_close_position_after_sl(found_pos, ts, price, reason, order_id=None):
        captured['close'] = (found_pos, ts, price, reason, order_id)

    engine._poll_close_order_price = fake_poll
    engine._close_position_after_sl = fake_close_position_after_sl

    changed = TradeEngine.sync_positions_from_exchange(
        engine,
        pd.Timestamp('2026-04-11 08:02:00'),
        100.0,
    )

    assert changed is True
    assert captured['poll'] == ('sl-remote-1', 98.0)
    assert captured['close'][0] is pos
    assert captured['close'][2] == 95.5
    assert captured['close'][3] == 'stop_loss_remote'
    assert captured['close'][4] == 'sl-remote-1'


def test_open_order_scan_binds_remote_stop_loss_before_fill_reconciliation():
    engine = make_engine(FakeDiscoveredStopExchange())
    pos = make_position()
    pos.side = 'short'
    engine.positions = [pos]

    captured = {}

    def fake_poll(order_id, fallback_price):
        captured['poll'] = (order_id, fallback_price)
        return 102.5

    def fake_close_position_after_sl(found_pos, ts, price, reason, order_id=None):
        captured['close'] = (found_pos, ts, price, reason, order_id)

    engine._poll_close_order_price = fake_poll
    engine._close_position_after_sl = fake_close_position_after_sl

    TradeEngine._maybe_sync_remote_orders(
        engine,
        pd.Timestamp('2026-04-11 08:01:00'),
        100.0,
    )

    assert pos.sl_order_id == 'sl-discovered-1'

    changed = TradeEngine.sync_positions_from_exchange(
        engine,
        pd.Timestamp('2026-04-11 08:02:00'),
        102.5,
    )

    assert changed is True
    assert captured['poll'] == ('sl-discovered-1', 102.0)
    assert captured['close'][0] is pos
    assert captured['close'][2] == 102.5
    assert captured['close'][3] == 'stop_loss_remote'
    assert captured['close'][4] == 'sl-discovered-1'


def test_sync_positions_uses_persisted_remote_stop_loss_id_when_position_lost_id():
    engine = make_engine(FakeSyncExchange())
    pos = make_position()
    engine.positions = [pos]

    captured = {}

    def fake_find_persisted(found_pos):
        captured['lookup'] = found_pos
        return 'sl-remote-1'

    def fake_poll(order_id, fallback_price):
        captured['poll'] = (order_id, fallback_price)
        return 95.5

    def fake_close_position_after_sl(found_pos, ts, price, reason, order_id=None):
        captured['close'] = (found_pos, ts, price, reason, order_id)

    engine._find_persisted_remote_stop_order_id = fake_find_persisted
    engine._poll_close_order_price = fake_poll
    engine._close_position_after_sl = fake_close_position_after_sl

    changed = TradeEngine.sync_positions_from_exchange(
        engine,
        pd.Timestamp('2026-04-11 08:02:00'),
        100.0,
    )

    assert changed is True
    assert captured['lookup'] is pos
    assert pos.sl_order_id == 'sl-remote-1'
    assert captured['poll'] == ('sl-remote-1', 98.0)
    assert captured['close'][0] is pos
    assert captured['close'][3] == 'stop_loss_remote'


class FakeRemoteTakeProfitExchange(FakeRemoteStopExchange):
    def __init__(self):
        super().__init__()
        self.open_orders = []
        self.cancelled = []
        self.position = None

    def place_order(self, **kwargs):
        self.calls.append(kwargs)
        order = Order(
            order_id='tp-remote-1',
            client_order_id=kwargs['client_order_id'],
            symbol=kwargs['symbol'],
            side=OrderSide(kwargs['side']),
            type=OrderType.LIMIT,
            status=OrderStatus.NEW,
            price=kwargs['price'],
            quantity=kwargs['quantity'],
        )
        self.open_orders.append(order)
        return order

    def get_open_orders(self, symbol, *, raise_on_error=False):
        return [order for order in self.open_orders if order.status == OrderStatus.NEW]

    def get_order(self, symbol, order_id):
        return next((order for order in self.open_orders if order.order_id == order_id), None)

    def get_position(self, symbol):
        return self.position

    def cancel_order(self, symbol, order_id):
        self.cancelled.append(order_id)
        return True


def test_single_take_profit_posts_reduce_only_limit_for_both_sides(monkeypatch):
    from core.config import config

    monkeypatch.setattr(config, 'TP_LEVELS', [1.02])
    monkeypatch.setattr(config, 'TP_SL_BASE_ON_ORDER_PRICE', True)

    for direction, close_side, target in [('long', 'SELL', 102.0), ('short', 'BUY', 98.0)]:
        engine = make_engine(FakeRemoteTakeProfitExchange())
        pos = make_position()
        pos.side = direction
        pos.benchmark_price = 100.0
        pos.entry_price = 101.0

        assert engine._ensure_single_take_profit_order(pos, pos.entry_time)
        assert engine._ensure_single_take_profit_order(pos, pos.entry_time)
        assert len(engine.exchange.calls) == 1
        call = engine.exchange.calls[0]
        assert call['side'] == close_side
        assert call['order_type'] == 'LIMIT'
        assert call['reduceOnly'] is True
        assert call['price'] == target
        assert call['quantity'] == pos.contracts


def test_remote_single_take_profit_does_not_close_from_candle(monkeypatch):
    from core.config import config

    engine = make_engine(FakeRemoteTakeProfitExchange())
    pos = make_position()
    calls = []
    monkeypatch.setattr(engine, '_market_close_for_tp', lambda *args: calls.append(args) or True)
    monkeypatch.setattr(config, 'TP_LEVELS', [1.01])
    row = {'high': 110, 'low': 99, 'close': 110}

    assert not engine.apply_take_profit(pos, pos.entry_time, row['close'], row)
    assert not calls

    monkeypatch.setattr(config, 'TP_LEVELS', [1.01, 1.02])
    monkeypatch.setattr(config, 'DRAWDOWN_POINTS', 0)
    assert engine.apply_take_profit(pos, pos.entry_time, row['close'], row)
    assert len(calls) == 1


def test_remote_take_profit_fill_is_reconciled_and_cancels_stop(monkeypatch):
    from core.config import config

    monkeypatch.setattr(config, 'TP_LEVELS', [1.02])
    engine = make_engine(FakeRemoteTakeProfitExchange())
    pos = make_position()
    engine.positions.append(pos)
    pos.sl_order_id = 'sl-remote-1'
    closed = []

    def close_position(position, ts, price, reason, **kwargs):
        closed.append((price, reason, kwargs['close_order_id']))
        engine.positions.remove(position)

    monkeypatch.setattr(engine, 'close_position', close_position)
    engine._ensure_single_take_profit_order(pos, pos.entry_time)
    order = engine.exchange.open_orders[0]
    order.status = OrderStatus.FILLED
    order.avg_price = 102.3
    order.filled_quantity = 3

    assert engine.sync_positions_from_exchange(pos.entry_time, 105)
    assert closed == [(102.3, 'take_profit_final', 'tp-remote-1')]
    assert engine.exchange.cancelled == ['sl-remote-1']


def test_remote_take_profit_reuses_open_order_after_position_restore(monkeypatch):
    from core.config import config

    monkeypatch.setattr(config, 'TP_LEVELS', [1.02])
    engine = make_engine(FakeRemoteTakeProfitExchange())
    original = make_position()
    assert engine._ensure_single_take_profit_order(original, original.entry_time)

    restored = make_position()
    restored.trace_id = 'new-trace-after-restart'
    assert engine._ensure_single_take_profit_order(restored, restored.entry_time)
    assert restored.tp_order_id == original.tp_order_id
    assert len(engine.exchange.calls) == 1


def test_remote_take_profit_reposts_cancelled_order_for_remaining_contracts(monkeypatch):
    from core.config import config

    monkeypatch.setattr(config, 'TP_LEVELS', [1.02])
    exchange = FakeRemoteTakeProfitExchange()
    engine = make_engine(exchange)
    pos = make_position()
    engine.positions.append(pos)
    assert engine._ensure_single_take_profit_order(pos, pos.entry_time)
    exchange.open_orders[0].status = OrderStatus.CANCELED
    exchange.position = {'position_amount': 2, 'entry_price': 100.0}

    assert engine.sync_positions_from_exchange(pos.entry_time, 101)
    remaining = engine.positions[0]
    assert remaining.id == pos.id
    assert remaining.entry_contracts == 3
    assert engine._ensure_single_take_profit_order(remaining, remaining.entry_time)
    assert len(exchange.calls) == 2
    assert exchange.calls[-1]['quantity'] == 2


def test_stop_loss_flat_position_cancels_pending_remote_take_profit(monkeypatch):
    from core.config import config

    monkeypatch.setattr(config, 'TP_LEVELS', [1.02])
    exchange = FakeRemoteTakeProfitExchange()
    engine = make_engine(exchange)
    pos = make_position()
    engine.positions.append(pos)
    assert engine._ensure_single_take_profit_order(pos, pos.entry_time)

    assert engine.sync_positions_from_exchange(pos.entry_time, 97.0)
    assert engine.positions == []
    assert exchange.cancelled == ['tp-remote-1']


def test_remote_take_profit_waits_when_open_order_lookup_fails(monkeypatch):
    from core.config import config

    monkeypatch.setattr(config, 'TP_LEVELS', [1.02])
    engine = make_engine(FakeRemoteTakeProfitExchange())
    pos = make_position()

    def unavailable(symbol, *, raise_on_error=False):
        assert raise_on_error
        raise ConnectionError('open order query failed')

    with monkeypatch.context() as patch:
        patch.setattr(engine.exchange, 'get_open_orders', unavailable)
        assert not engine._ensure_single_take_profit_order(pos, pos.entry_time)
        assert not engine.exchange.calls

    assert engine._ensure_single_take_profit_order(pos, pos.entry_time)
    assert len(engine.exchange.calls) == 1
