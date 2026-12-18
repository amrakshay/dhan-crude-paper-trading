"""BTST Options (Sanket), Phase 6: the read-only API behind /btst-options, and its alerts."""
import os
from datetime import date
from decimal import Decimal

import httpx

from src.btst_options.database.db_models.btst_options_models import (
    RUN_MARK,
    STATUS_COMPLETED,
    BtstOptionsSession,
)
from src.btst_options.database.db_operations.btst_options_repository import (
    BtstOptionsCandidateRepository,
    BtstOptionsLegRepository,
)
from src.btst_options.services import leg_states as S
from src.core.time_utils import ist_now, utc_now
from src.logging_config import get_logger
from tests.conftest import login_as

KEY = "nse-btst-options"


async def _seed(auth_client, db_session):
    created = await auth_client.post("/api/portfolios", json={
        "name": "BTST Options api", "strategies": [KEY], "openingBalance": "300000"})
    assert created.status_code in (200, 201), created.text
    pid = created.json()["id"]
    today = ist_now().date()
    record = BtstOptionsSession(
        strategy_key=KEY, portfolio_id=pid, session_date=today, run_kind=RUN_MARK,
        status=STATUS_COMPLETED, started_at=utc_now(), completed_at=utc_now(),
        spot=Decimal("26000"), lots=6, equity=Decimal("300000"), message="Marked")
    db_session.add(record)
    await db_session.flush()
    await BtstOptionsCandidateRepository(db_session).add_many([
        {"session_id": record.id, "option_type": "CE", "security_id": "1", "strike": Decimal("26300"),
         "price": Decimal("60"), "in_range": True, "chosen": True},
        {"session_id": record.id, "option_type": "CE", "security_id": "2", "strike": Decimal("26200"),
         "price": Decimal("80"), "in_range": False, "chosen": False},
    ])
    legs = BtstOptionsLegRepository(db_session)
    armed = await legs.create(
        state=S.ARMED, reason="marked", at=utc_now(), strategy_key=KEY, portfolio_id=pid,
        mark_session_id=record.id, session_date=today, option_type="CE", security_id="1",
        display_name="NIFTY 26300 CALL", strike=Decimal("26300"), expiry_date=date(2026, 12, 29),
        lot_size=65, mark_price=Decimal("60"), trigger_price=Decimal("90"), lots=6)
    await legs.create(
        state=S.NO_STRIKE, reason="No PE priced Rs 50-75", at=utc_now(), strategy_key=KEY,
        portfolio_id=pid, mark_session_id=record.id, session_date=today, option_type="PE")
    await db_session.commit()
    return pid, record.id, armed.id


async def test_the_overview_shows_todays_legs_the_journal_and_the_rules(auth_client, db_session):
    pid, _, _ = await _seed(auth_client, db_session)
    response = await auth_client.get(f"/api/btst-options/overview?portfolioId={pid}")
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["portfolioId"] == pid and body["label"] == "BTST Options (Sanket)"
    sides = {leg["side"]: leg for leg in body["todayLegs"]}
    assert sides["CE"]["state"] == "ARMED" and sides["CE"]["trigger"] == "90.0000"
    assert sides["PE"]["state"] == "NO_STRIKE" and sides["PE"]["stateHelp"]
    # Unmeasured is null, never 0.
    assert sides["CE"]["ltp"] is None and sides["CE"]["distancePercent"] is None
    assert body["performance"]["trades"] == 0 and "nothing to measure" in body["performance"]["note"]
    assert body["money"]["equity"] is not None
    assert body["rules"]["triggerMultiple"] == "1.5" and body["rules"]["markAt"] == "09:20"
    assert body["backtest"]["holdout"]["verdict"] == "FAILED"
    assert body["journal"][0]["runs"][0]["kind"] == "MARK"


async def test_the_candidates_and_the_leg_history_are_readable(auth_client, db_session):
    _, session_id, leg_id = await _seed(auth_client, db_session)
    marks = (await auth_client.get(f"/api/btst-options/marks/{session_id}/candidates")).json()
    assert [c["chosen"] for c in marks["candidates"]].count(True) == 1
    events = (await auth_client.get(f"/api/btst-options/legs/{leg_id}/events")).json()
    assert events[0]["to"] == "ARMED"
    assert (await auth_client.get("/api/btst-options/marks/999999/candidates")).status_code == 404


async def test_health_is_admin_only_and_the_rest_is_open_to_a_user(auth_client):
    created = await auth_client.post("/api/users", json={
        "email": "btstopt-reader@abc.com", "firstName": "Read", "lastName": "Only",
        "password": "Sup3rSecret!pass", "role": "ROLE_USER", "mustChangePassword": False})
    assert created.status_code in (200, 201), created.text
    import main

    transport = httpx.ASGITransport(app=main.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        await login_as(client, "btstopt-reader@abc.com", "Sup3rSecret!pass")
        assert (await client.get("/api/btst-options/overview")).status_code == 200
        assert (await client.get("/api/btst-options/health")).status_code == 403
    assert (await auth_client.get("/api/btst-options/health")).status_code == 200


async def test_an_anonymous_caller_reads_nothing(api_client):
    assert (await api_client.get("/api/btst-options/overview")).status_code == 401
    assert (await api_client.get("/api/btst-options/health")).status_code == 401


async def test_neither_payload_serves_a_secret(auth_client, db_session):
    from src import log_redaction

    await _seed(auth_client, db_session)
    secret = "btst-options-secret-DO-NOT-SHOW-77c1"
    log_redaction.register_secret(secret)
    get_logger("btst_options.execution").warning("sell refused using %s", secret)
    for path in ("/api/btst-options/overview", "/api/btst-options/health"):
        response = await auth_client.get(path)
        assert response.status_code == 200, response.text
        assert secret not in response.text
        for name in ("APP_JWT_SECRET", "APP_ENCRYPTION_KEY", "APP_ADMIN_PASSWORD"):
            value = os.environ.get(name)
            if value and len(value) >= 9:
                assert value not in response.text
        assert "access_token" not in response.text and "accessToken" not in response.text


def test_its_three_alert_rules_appear_on_its_page_and_on_no_other_strategys():
    from src.connections.services import alert_catalogue as c

    mine = {rule.key for rule in c.rules_for(KEY)}
    assert {c.EVENT_BTST_OPTIONS_EXIT_STUCK, c.EVENT_BTST_OPTIONS_PREFLIGHT,
            c.EVENT_BTST_OPTIONS_MARK_FAILED} <= mine
    for other in ("nse-btst-overnight", "nse-swing-momentum"):
        assert not {rule.key for rule in c.rules_for(other)} & {
            c.EVENT_BTST_OPTIONS_EXIT_STUCK, c.EVENT_BTST_OPTIONS_PREFLIGHT,
            c.EVENT_BTST_OPTIONS_MARK_FAILED}
    # The BTST equity exit rule is not this strategy's either.
    assert c.EVENT_BTST_EXIT_INCOMPLETE not in mine
