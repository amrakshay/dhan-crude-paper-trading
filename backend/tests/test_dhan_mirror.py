"""The Zen mirror: real NIFTY option fills copied into paper (DHAN_MIRROR_PLAN.md).

Four layers, each tested on its own terms:

  * the parser -- both Dhan shapes, and the undocumented cases handled
    defensively (status casing, partial fills by quantity, foreign segments);
  * his tracked position -- entry, exit, through zero, his gross P&L;
  * the engine against a real book and a real portfolio -- what is copied,
    what is journalled and not copied, and that paper never holds what he
    does not;
  * the stream against a local fake of Dhan's socket -- the login is the only
    thing sent, and a pushed fill reaches the journal.
"""
import asyncio
import json
from datetime import datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import select

from src.core.time_utils import IST, ist_today, utc_now
from src.database.session import get_session_factory, session_scope
from src.instruments.database.db_operations.instrument_repository import InstrumentRepository
from src.market.services.feed_manager import get_feed_manager
from src.mirror.database.db_models.mirror_models import (
    MirrorFill,
    MirrorPosition,
)
from src.mirror.services import order_update_parser as parser
from src.mirror.services.mirror_engine import (
    MirrorEngine,
    apply_to_position,
    split_legs,
)
from src.orders.database.db_models.order_model import Order
from src.positions.database.db_models.position_model import Position
from src.strategies.services.strategy_registry import get_strategy_registry

KEY = "nse-dhan-mirror"
EXPIRY = ist_today() + timedelta(days=7)
LOT = 65
CE = "71001"
PE = "71002"
FOREIGN = "71099"     # a BANKNIFTY option: not mirrored

DEPTH = [
    (5000, 5000, 9, 9, 99.5, 100.5),
    (5000, 5000, 9, 9, 99.0, 101.0),
    (0, 0, 0, 0, 0.0, 0.0),
    (0, 0, 0, 0, 0.0, 0.0),
    (0, 0, 0, 0, 0.0, 0.0),
]


def _message(order_no="5001", security_id=CE, side="B", traded=65, avg=100.0,
             status="TRADED", product="I", when="2026-11-25 10:59:58", **extra):
    data = {
        "Exchange": "NSE", "Segment": "D", "SecurityId": security_id, "OrderNo": order_no,
        "ExchOrderNo": "1100000000" + order_no, "Product": product, "TxnType": side,
        "OrderType": "MKT", "Quantity": traded, "TradedQty": traded, "RemainingQuantity": 0,
        "AvgTradedPrice": avg, "TradedPrice": avg, "Status": status, "LotSize": LOT,
        "LastUpdatedTime": when, "DisplayName": "NIFTY 25000 CE", "AlgoId": "ZEN",
    }
    data.update(extra)
    return {"Data": data, "Type": "order_alert"}


# --- 1. the parser ---------------------------------------------------------------

def test_a_stream_message_becomes_a_fill_state_whatever_the_status_casing():
    for status in ("TRADED", "Traded", "PART_TRADED", "Pending"):
        state = parser.from_stream(_message(status=status))
        assert state is not None
        assert (state.side, state.traded_quantity, state.average_price) == ("BUY", 65, Decimal("100.0"))
        assert state.product == "INTRADAY"
        assert state.status == status.upper()
        assert state.his_time_ist == datetime(2026, 11, 25, 10, 59, 58, tzinfo=IST)


def test_a_message_with_nothing_traded_is_not_a_fill():
    assert parser.from_stream(_message(traded=0)) is None
    assert parser.from_stream({"Type": "something_else", "Data": {}}) is None
    assert parser.from_stream({"Data": "not a dict", "Type": "order_alert"}) is None


def test_products_map_to_ours_and_the_rest_are_not_copyable():
    assert parser.from_stream(_message(product="M")).product == "CARRYFORWARD"
    assert parser.from_stream(_message(product="C")).product is None


def test_the_trade_book_folds_trades_into_one_cumulative_state_per_order():
    rows = [
        {"orderId": "9", "securityId": CE, "transactionType": "SELL", "tradedQuantity": 65,
         "tradedPrice": 100.0, "productType": "INTRADAY", "exchangeTime": "2026-11-25 10:00:01"},
        {"orderId": "9", "securityId": CE, "transactionType": "SELL", "tradedQuantity": 65,
         "tradedPrice": 102.0, "productType": "INTRADAY", "exchangeTime": "2026-11-25 10:00:03"},
    ]
    [state] = parser.from_trade_book(rows)
    assert (state.side, state.traded_quantity, state.average_price) == ("SELL", 130, Decimal("101"))
    assert state.his_time_ist == datetime(2026, 11, 25, 10, 0, 3, tzinfo=IST)


def test_his_price_for_a_second_partial_is_derived_from_the_change_in_average():
    first = parser.from_stream(_message(traded=65, avg=100.0))
    assert parser.delta_price(0, None, first) == Decimal("100.0")
    second = parser.from_stream(_message(traded=130, avg=101.0))
    assert parser.delta_price(65, Decimal("100"), second) == Decimal("102")


# --- 2. his tracked position -------------------------------------------------------

def test_a_fill_is_an_entry_an_exit_or_both_through_zero():
    assert split_legs(0, 65) == [("ENTRY", 65)]
    assert split_legs(65, 65) == [("ENTRY", 65)]
    assert split_legs(130, -65) == [("EXIT", 65)]
    assert split_legs(65, -130) == [("EXIT", 65), ("ENTRY", 65)]
    assert split_legs(-65, 65) == [("EXIT", 65)]


def test_his_gross_pnl_is_booked_on_the_exit_against_his_average():
    position = MirrorPosition(net_quantity=0, realized_pnl=Decimal("0"))
    apply_to_position(position, "SELL", 65, Decimal("120"))       # a short, as Zen sells
    apply_to_position(position, "SELL", 65, Decimal("110"))
    assert position.net_quantity == -130 and position.average_price == Decimal("115")
    [leg] = apply_to_position(position, "BUY", 65, Decimal("100"))
    assert leg.leg == "EXIT" and leg.realized == Decimal("975.00")    # (115 - 100) x 65
    assert position.net_quantity == -65


# --- 3. the engine against a real book -------------------------------------------------

def _row(security_id, strike, option_type, underlying="NIFTY"):
    return {
        "security_id": security_id, "exchange_id": "NSE", "exchange_segment": "NSE_FNO",
        "segment_code": 2, "instrument_type": "OPTIDX", "underlying_symbol": underlying,
        "underlying_scrip": 26000,
        "trading_symbol": f"{underlying} {strike} {'CALL' if option_type == 'CE' else 'PUT'}",
        "display_name": f"{underlying} {strike} {option_type}",
        "expiry_date": EXPIRY, "strike_price": Decimal(strike), "option_type": option_type,
        "lot_size": LOT, "tick_size": Decimal("0.05"), "is_active": True, "refreshed_at": utc_now(),
    }


async def _seed():
    session = get_session_factory()()
    try:
        await InstrumentRepository(session).upsert_many([
            _row(CE, 25000, "CE"), _row(PE, 25000, "PE"),
            _row(FOREIGN, 55000, "CE", underlying="BANKNIFTY"),
        ])
        await session.commit()
    finally:
        await session.close()
    book = get_feed_manager().book
    for security_id in (CE, PE):
        book.register_instrument(security_id, {"tradingSymbol": "NIFTY", "optionType": "CE",
                                               "strikePrice": 25000.0, "lotSize": LOT, "tickSize": 0.05})
        book.apply_packet({"security_id": security_id, "segment": 2, "ltp": 100.0, "depth": DEPTH})


@pytest.fixture
async def mirror(auth_client, monkeypatch):
    monkeypatch.setattr("src.core.time_utils.ist_now",
                        lambda: datetime(2026, 11, 25, 11, 0, tzinfo=IST))
    await _seed()
    response = await auth_client.post(
        "/api/portfolios",
        json={"name": "Zen Credit Spread", "strategies": [KEY], "openingBalance": "200000"},
    )
    assert response.status_code in (200, 201), response.text
    registry = get_strategy_registry()
    registry.set_armed(KEY, True)
    yield response.json()["id"]
    registry.set_armed(KEY, False)
    get_feed_manager().book.clear()


async def _apply(message, source="STREAM"):
    async with session_scope() as session:
        fills = await MirrorEngine(session).apply(parser.from_stream(message), source)
        return [(f.leg, f.outcome, f.paper_quantity, f.reason) for f in fills]


async def _paper_net(security_id=CE):
    async with session_scope() as session:
        rows = (await session.execute(select(Position).where(
            Position.strategy_key == KEY, Position.security_id == security_id,
            Position.is_open.is_(True)))).scalars().all()
        return sum(int(p.net_quantity) for p in rows)


async def test_an_armed_mirror_copies_his_buy_at_its_own_price(mirror):
    [(leg, outcome, quantity, _)] = await _apply(_message())
    assert (leg, outcome, quantity) == ("ENTRY", "COPIED", 65)
    async with session_scope() as session:
        fill = (await session.execute(select(MirrorFill))).scalars().one()
        order = await session.get(Order, fill.order_id)
    assert order.strategy_key == KEY and order.portfolio_id == mirror
    assert order.product == "INTRADAY"
    # Paper pays the ask plus its slippage -- not his 100.
    assert Decimal(fill.paper_price) >= Decimal("100.5")
    assert Decimal(fill.his_price) == Decimal("100.0")
    assert await _paper_net() == 65


async def test_the_same_message_twice_is_copied_once(mirror):
    await _apply(_message())
    assert await _apply(_message()) == []
    assert await _paper_net() == 65


async def test_a_second_partial_fill_copies_only_the_increase(mirror):
    await _apply(_message(traded=65, status="PART_TRADED"))
    [(leg, outcome, quantity, _)] = await _apply(_message(traded=130, avg=101.0))
    assert (leg, outcome, quantity) == ("ENTRY", "COPIED", 65)
    assert await _paper_net() == 130


async def test_his_exit_closes_paper_and_books_his_pnl(mirror):
    await _apply(_message(order_no="1", side="B", avg=100.0))
    [(leg, outcome, quantity, _)] = await _apply(_message(order_no="2", side="S", avg=110.0))
    assert (leg, outcome, quantity) == ("EXIT", "COPIED", 65)
    assert await _paper_net() == 0
    async with session_scope() as session:
        exit_fill = (await session.execute(
            select(MirrorFill).where(MirrorFill.leg == "EXIT"))).scalars().one()
    assert Decimal(exit_fill.his_realized_pnl) == Decimal("650.00")


async def test_an_unarmed_mirror_journals_and_places_nothing(mirror):
    get_strategy_registry().set_armed(KEY, False)
    [(leg, outcome, quantity, _)] = await _apply(_message())
    assert (leg, outcome, quantity) == ("ENTRY", "NOT_ARMED", None)
    assert await _paper_net() == 0
    async with session_scope() as session:
        his = (await session.execute(select(MirrorPosition))).scalars().one()
    assert his.net_quantity == 65, "his position is tracked even when nothing is copied"


async def test_an_entry_found_only_in_the_trade_book_is_missed_but_an_exit_is_copied(mirror):
    await _apply(_message(order_no="1"))                                   # live entry
    async with session_scope() as session:
        rows = [
            {"orderId": "7", "securityId": PE, "transactionType": "BUY", "tradedQuantity": 65,
             "tradedPrice": 50.0, "productType": "INTRADAY", "exchangeTime": "2026-11-25 10:30:00"},
            {"orderId": "8", "securityId": CE, "transactionType": "SELL", "tradedQuantity": 65,
             "tradedPrice": 105.0, "productType": "INTRADAY", "exchangeTime": "2026-11-25 10:40:00"},
        ]
        outcomes = []
        for state in parser.from_trade_book(rows):
            outcomes += [(f.security_id, f.leg, f.outcome)
                         for f in await MirrorEngine(session).apply(state, "TRADE_BOOK")]
    assert (PE, "ENTRY", "MISSED") in outcomes
    assert (CE, "EXIT", "COPIED") in outcomes
    assert await _paper_net(PE) == 0 and await _paper_net(CE) == 0


async def test_a_trade_book_reread_of_a_fill_the_stream_delivered_is_ignored(mirror):
    await _apply(_message(order_no="5001"))
    async with session_scope() as session:
        rows = [{"orderId": "5001", "securityId": CE, "transactionType": "BUY",
                 "tradedQuantity": 65, "tradedPrice": 100.0, "productType": "INTRADAY"}]
        [state] = parser.from_trade_book(rows)
        assert await MirrorEngine(session).apply(state, "TRADE_BOOK") == []
    assert await _paper_net() == 65


async def test_anything_but_a_nifty_index_option_is_not_even_journalled(mirror):
    assert await _apply(_message(security_id=FOREIGN)) == []
    assert await _apply(_message(security_id="123456", DisplayName="RELIANCE")) == []
    async with session_scope() as session:
        assert (await session.execute(select(MirrorFill))).scalars().all() == []


async def test_a_quantity_that_is_not_whole_lots_is_journalled_and_not_copied(mirror):
    [(leg, outcome, _, reason)] = await _apply(_message(traded=30))
    assert (leg, outcome) == ("ENTRY", "IGNORED") and "whole number" in reason
    assert await _paper_net() == 0


async def test_an_exit_never_sells_more_than_paper_holds(mirror):
    get_strategy_registry().set_armed(KEY, False)
    await _apply(_message(order_no="1"))                  # his entry, not copied
    get_strategy_registry().set_armed(KEY, True)
    [(leg, outcome, _, _)] = await _apply(_message(order_no="2", side="S"))
    assert (leg, outcome) == ("EXIT", "NOTHING_HELD")
    assert await _paper_net() == 0, "an exit with nothing held must not open a short"


async def test_paper_is_squared_to_him_when_it_holds_what_he_does_not(mirror):
    await _apply(_message(order_no="1"))
    # His position goes flat by a route the engine did not see as a fill.
    async with session_scope() as session:
        his = (await session.execute(select(MirrorPosition))).scalars().one()
        his.net_quantity = 0
        await session.commit()
        engine = MirrorEngine(session)
        made = await engine.square_to_him(await engine._portfolios())  # noqa: SLF001
    assert [f.outcome for f in made] == ["SAFETY_CLOSE"]
    assert await _paper_net() == 0


async def test_the_overview_pairs_his_price_with_papers(mirror, auth_client):
    await _apply(_message())
    response = await auth_client.get("/api/mirror/overview")
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["armed"] is True and body["portfolioId"] == mirror
    [row] = body["fills"]
    assert row["hisPrice"] == "100.00" and row["outcome"] == "COPIED"
    assert Decimal(row["slippage"]["perUnit"]) > 0, "positive is worse for paper"
    assert body["summary"]["copyRate"] == 100.0
    assert body["hisPositions"][0]["netQuantity"] == 65


# --- 4. the stream against a local fake of Dhan's socket ---------------------------------

async def test_the_stream_sends_only_the_login_and_a_pushed_fill_reaches_the_journal(
    mirror, monkeypatch
):
    from websockets.asyncio.server import serve

    from src.market.services import dhan_order_update_client as client
    from src.mirror.services.mirror_stream import MirrorStream

    monkeypatch.setattr(client, "credentials", lambda: ("1000000001", "test-jwt"))
    get_strategy_registry().set_armed(KEY, False)
    received = []

    async def fake_dhan(socket):
        async for raw in socket:
            received.append(json.loads(raw))
            await socket.send(json.dumps(_message(order_no="42")))
            await asyncio.sleep(0.3)
            await socket.close()
            return

    async def empty_trade_book(url=None):
        return []

    monkeypatch.setattr(client, "fetch_todays_fills", empty_trade_book)
    monkeypatch.setattr("src.config_utils.get_property_value_boolean",
                        lambda key, default=None: False if key == "market_feed.synthetic_feed"
                        else (True if default is None else default))
    async with serve(fake_dhan, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        stream = MirrorStream(url=f"ws://127.0.0.1:{port}")
        await stream.start()
        for _ in range(50):
            await asyncio.sleep(0.1)
            async with session_scope() as session:
                if (await session.execute(select(MirrorFill))).scalars().all():
                    break
        await stream.stop()

    assert received == [{"LoginReq": {"MsgCode": 42, "ClientId": "1000000001",
                                      "Token": "test-jwt"}, "UserType": "SELF"}]
    async with session_scope() as session:
        [fill] = (await session.execute(select(MirrorFill))).scalars().all()
    assert (fill.dhan_order_no, fill.outcome, fill.source) == ("42", "NOT_ARMED", "STREAM")


async def test_the_stream_does_not_connect_while_the_strategy_is_off(monkeypatch):
    from src.market.services import dhan_order_update_client as client
    from src.mirror.services.mirror_stream import MirrorStream

    attempts = []

    async def never(url=None):
        attempts.append(url)
        if False:
            yield {}

    monkeypatch.setattr(client, "stream_messages", never)
    registry = get_strategy_registry()
    registry.set_enabled(KEY, False)
    try:
        stream = MirrorStream()
        await stream.start()
        await asyncio.sleep(0.3)
        await stream.stop()
    finally:
        registry.set_enabled(KEY, True)
    assert attempts == []
    assert stream.state == "STOPPED"


# --- 5. the 2026-12-07 fixes: a revoked login, a stale master, the history -------

def _history_row(order_id, security_id, side, quantity, price, when, symbol="NIFTY 08 DEC 25250 PUT",
                 trade_id=None):
    return {"orderId": order_id, "exchangeTradeId": trade_id or f"T{order_id}",
            "securityId": security_id, "transactionType": side, "tradedQuantity": quantity,
            "tradedPrice": price, "productType": "MARGIN", "exchangeTime": when,
            "createTime": "NA", "customSymbol": symbol}


async def test_the_history_is_read_page_by_page_until_an_empty_page(monkeypatch):
    from datetime import date

    from src.market.services import dhan_order_update_client as client

    asked = []

    async def page(url=None):
        asked.append(url)
        n = int(url.rsplit("/", 1)[-1])
        return [_history_row(str(n), CE, "BUY", 65, 10.0, "2026-12-04T10:15:55")] if n < 2 else []

    monkeypatch.setattr(client, "fetch_todays_fills", page)
    rows = await client.fetch_fills_between(date(2026, 11, 29), date(2026, 12, 7))
    assert len(rows) == 2
    assert asked == [f"{client.TRADE_BOOK_URL}/2026-11-29/2026-12-07/{n}" for n in range(3)]


def test_a_trade_read_twice_through_history_and_today_is_counted_once():
    from src.mirror.services.mirror_stream import _unique_trades

    row = _history_row("9", CE, "SELL", 65, 134.05, "2026-12-07T10:15:55")
    assert len(_unique_trades([row, dict(row)])) == 1
    [state] = parser.from_trade_book(_unique_trades([row, dict(row)]))
    assert state.traded_quantity == 65


async def test_a_nifty_fill_our_master_does_not_know_is_journalled_once_not_dropped(mirror):
    message = _message(order_no="77", security_id="55555", DisplayName="NIFTY 08 DEC 25250 PUT")
    [(leg, outcome, _, reason)] = await _apply(message)
    assert outcome == "IGNORED" and "instrument master" in reason
    assert await _apply(message) == [], "journalled once per order, not on every re-read"
    banknifty = _message(order_no="78", security_id="55556", DisplayName="BANKNIFTY 08 DEC 55000 PUT")
    assert await _apply(banknifty) == [], "another underlying stays silent"


async def test_catch_up_rebuilds_a_position_opened_while_the_stream_was_deaf(mirror, monkeypatch):
    """The live case of 2026-12-07: Zen opened a spread on 4 Dec, unseen.

    Read from the history, both legs are journalled MISSED (nothing copied
    late) and his position is known -- so when Zen exits, the exit is an EXIT
    and paper does not open a naked short.
    """
    from src.market.services import dhan_order_update_client as client
    from src.mirror.services.mirror_stream import MirrorStream

    async def today(url=None):
        return []

    async def history(from_date, to_date, url=None):
        return [_history_row("1", PE, "BUY", 65, 35.75, "2026-12-04T10:15:54"),
                _history_row("2", CE, "SELL", 65, 134.05, "2026-12-04T10:15:55")]

    monkeypatch.setattr(client, "fetch_todays_fills", today)
    monkeypatch.setattr(client, "fetch_fills_between", history)
    stream = MirrorStream()

    async def since():
        from datetime import date
        return date(2026, 11, 29)

    monkeypatch.setattr(stream, "tracking_since", since)
    monkeypatch.setattr("src.mirror.services.mirror_stream.ist_today",
                        lambda: __import__("datetime").date(2026, 12, 7))
    result = await stream.reconcile()
    assert result["ok"]
    async with session_scope() as session:
        fills = (await session.execute(select(MirrorFill))).scalars().all()
        his = {p.security_id: p.net_quantity for p in
               (await session.execute(select(MirrorPosition))).scalars().all()}
    assert sorted(f.outcome for f in fills) == ["MISSED", "MISSED"]
    assert his == {PE: 65, CE: -65}
    # Zen exits: buys back the short call. An EXIT, and paper held nothing.
    [(leg, outcome, _, _)] = await _apply(_message(order_no="3", security_id=CE, side="B", avg=120.0))
    assert (leg, outcome) == ("EXIT", "NOTHING_HELD")
    assert await _paper_net(CE) == 0, "no paper position opened by his exit"


async def test_the_stream_reconnects_when_the_token_is_renewed(mirror, monkeypatch):
    """Dhan keeps the socket open after revoking its token; the app must not."""
    from websockets.asyncio.server import serve

    from src.market.services import dhan_order_update_client as client
    from src.mirror.services.mirror_stream import MirrorStream

    tokens = {"value": "token-one"}
    logins = []
    monkeypatch.setattr(client, "credentials", lambda: ("1000000001", tokens["value"]))

    async def nothing(*args, **kwargs):
        return []

    monkeypatch.setattr(client, "fetch_todays_fills", nothing)
    monkeypatch.setattr(client, "fetch_fills_between", nothing)
    monkeypatch.setattr("src.config_utils.get_property_value_boolean",
                        lambda key, default=None: False if key == "market_feed.synthetic_feed"
                        else (True if default is None else default))

    async def hold_open(socket):
        async for raw in socket:
            logins.append(json.loads(raw)["LoginReq"]["Token"])
        # never closes on its own: that is Dhan's behaviour being modelled

    async with serve(hold_open, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        stream = MirrorStream(url=f"ws://127.0.0.1:{port}")
        monkeypatch.setattr(stream, "ensure_instruments", nothing)
        await stream.start()
        for _ in range(30):
            await asyncio.sleep(0.1)
            if logins:
                break
        tokens["value"] = "token-two"
        for _ in range(60):
            await asyncio.sleep(0.1)
            if len(logins) >= 2:
                break
        await stream.stop()
    assert logins[:2] == ["token-one", "token-two"]
    assert stream.token_reconnects >= 1


# --- 6. his contracts that expire with no trade ---------------------------------

EXPIRED_PE = "71050"


async def _seed_expired_spread(expiry):
    session = get_session_factory()()
    try:
        row = _row(EXPIRED_PE, 25650, "PE")
        row["expiry_date"] = expiry
        await InstrumentRepository(session).upsert_many([row])
        session.add(MirrorPosition(strategy_key=KEY, security_id=EXPIRED_PE,
                                   trading_symbol="NIFTY 25650 PUT", net_quantity=-65,
                                   average_price=Decimal("134.05"), realized_pnl=Decimal("0")))
        await session.commit()
    finally:
        await session.close()


async def test_his_expired_short_put_is_settled_at_intrinsic_from_the_official_close(mirror):
    expiry = ist_today() - timedelta(days=1)
    await _seed_expired_spread(expiry)
    asked = []

    async def close(symbol, kind, day, scrip):
        asked.append((symbol, kind, day, scrip))
        return 25600.0                       # 50 points under the 25650 strike

    async with session_scope() as session:
        [fill] = await MirrorEngine(session).expire_tracked(
            datetime.combine(ist_today(), datetime.min.time()).replace(hour=10, tzinfo=IST), close)
    assert asked == [("NIFTY", "OPTIDX", expiry, 13)]
    assert (fill.outcome, fill.side, fill.leg, fill.quantity) == ("EXPIRED", "BUY", "EXIT", 65)
    assert Decimal(fill.his_price) == Decimal("50.00")
    # Short at 134.05, settled at 50: (134.05 - 50) x 65.
    assert Decimal(fill.his_realized_pnl) == Decimal("5463.25")
    async with session_scope() as session:
        his = await session.get(MirrorPosition, 1) or (await session.execute(
            select(MirrorPosition).where(MirrorPosition.security_id == EXPIRED_PE))).scalars().one()
        assert his.net_quantity == 0


async def test_settlement_waits_for_the_official_close_and_never_guesses(mirror):
    await _seed_expired_spread(ist_today() - timedelta(days=1))

    async def unpublished(symbol, kind, day, scrip):
        return None

    async with session_scope() as session:
        assert await MirrorEngine(session).expire_tracked(
            datetime.now(IST), unpublished) == []
        his = (await session.execute(select(MirrorPosition).where(
            MirrorPosition.security_id == EXPIRED_PE))).scalars().one()
        assert his.net_quantity == -65, "still open until the close is known"


async def test_nothing_settles_on_expiry_day_before_settlement_time(mirror):
    await _seed_expired_spread(ist_today())

    async def close(symbol, kind, day, scrip):
        raise AssertionError("must not even ask for a close before settle_after")

    async with session_scope() as session:
        at_noon = datetime.combine(ist_today(), datetime.min.time()).replace(hour=12, tzinfo=IST)
        assert await MirrorEngine(session).expire_tracked(at_noon, close) == []


# --- the trade-book poll: the stream's backstop (2026-12-08) ---------------------
# On 7 and 8 Dec the socket stayed CONNECTED through four of Zen's fills and
# delivered none; the trade book had every one of them.

def _ist_stamp(seconds_ago):
    from datetime import timedelta, timezone

    # Against utc_now -- what the engine measures age with -- because the
    # fixture freezes ist_now for the market clock.
    return (utc_now().replace(tzinfo=timezone.utc).astimezone(IST)
            - timedelta(seconds=seconds_ago)).strftime("%Y-%m-%dT%H:%M:%S")


def _polling_stream(monkeypatch, rows, open_=True):
    from src.market.services import dhan_order_update_client as client
    from src.mirror.services.mirror_stream import MirrorStream

    calls = []

    async def today(url=None):
        calls.append(url)
        if isinstance(rows, Exception):
            raise rows
        return rows

    monkeypatch.setattr(client, "fetch_todays_fills", today)
    stream = MirrorStream()
    monkeypatch.setattr(stream, "market_open", lambda: open_)
    return stream, calls


async def _journal():
    async with session_scope() as session:
        return (await session.execute(select(MirrorFill).order_by(MirrorFill.id))).scalars().all()


async def test_a_fresh_entry_found_by_the_poll_is_copied(mirror, monkeypatch):
    rows = [{**_history_row("41", CE, "BUY", 65, 100.0, _ist_stamp(5)), "productType": "INTRADAY"}]
    stream, _ = _polling_stream(monkeypatch, rows)
    assert await stream.poll() == 1
    [fill] = await _journal()
    assert (fill.leg, fill.outcome, fill.source) == ("ENTRY", "COPIED", "TRADE_POLL"), fill.reason
    assert await _paper_net() == 65
    assert stream.polls == 1


async def test_an_entry_the_poll_finds_after_the_copy_window_is_missed(mirror, monkeypatch):
    rows = [_history_row("42", CE, "BUY", 65, 100.0, _ist_stamp(300))]
    stream, _ = _polling_stream(monkeypatch, rows)
    await stream.poll()
    [fill] = await _journal()
    assert fill.outcome == "MISSED" and "copy window" in fill.reason
    assert await _paper_net() == 0


async def test_the_poll_and_the_stream_never_copy_one_fill_twice(mirror, monkeypatch):
    rows = [{**_history_row("43", CE, "BUY", 65, 100.0, _ist_stamp(3)), "productType": "INTRADAY"}]
    stream, _ = _polling_stream(monkeypatch, rows)
    await stream.poll()
    await stream.poll()
    assert await _apply(_message(order_no="43")) == [], "the stream arriving late adds nothing"
    assert len(await _journal()) == 1
    assert await _paper_net() == 65


async def test_the_poll_reads_nothing_while_the_market_is_shut(mirror, monkeypatch):
    stream, calls = _polling_stream(monkeypatch, [], open_=False)
    assert await stream.poll() == 0
    assert calls == [], "no trade-book request outside the session"


async def test_a_failed_poll_is_counted_and_does_not_end_the_session(mirror, monkeypatch):
    from src.market.services import dhan_order_update_client as client

    stream, _ = _polling_stream(monkeypatch, client.OrderUpdateUnavailable("Trade book returned HTTP 500."))
    assert await stream.poll() == 0
    assert stream.poll_errors == 1 and "500" in stream.last_poll_error
    assert stream.status()["pollErrors"] == 1
