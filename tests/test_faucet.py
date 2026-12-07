from decimal import Decimal
from unittest.mock import MagicMock, patch

import threading

import pytest
import requests
from eth_account import Account

from primedelta import (
    BackendUnavailable,
    CannotCraft,
    FaucetCooldown,
    FaucetError,
    FaucetNotAvailable,
    PrimeDelta,
)
from primedelta.primedelta import _wait_text
from primedelta.primedelta_client import APIError
from primedelta.types import FaucetDripStatus, FaucetTier

KEY = "0x" + "3" * 64
WALLET = Account.from_key(KEY).address
OTHER = "0x0000000000000000000000000000000000000001"


class _Resp:
    def __init__(self, status_code, json_data=None):
        self.status_code = status_code
        self._json = json_data
        self.content = b"" if json_data is None else b"{}"

    def json(self):
        if self._json is None:
            raise ValueError("no body")
        return self._json

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(str(self.status_code))


def _drip(status="QUEUED", tier="IDENTIFIED", tx_hash=None, address=WALLET):
    return {
        "id": 7,
        "address": address,
        "tier": tier,
        "amount": "0.8",
        "status": status,
        "txHash": tx_hash,
        "createdAt": "2026-12-07T12:00:00.123456Z",
    }


def _pd_over_http(responses):
    with patch("primedelta.primedelta.Web3"):
        pd = PrimeDelta(private_key=KEY, web3_provider_url="http://x")
    session = MagicMock()
    session.get.return_value = _Resp(200, {"csrfToken": "tok"})
    session.request.side_effect = responses
    pd._primedelta_client._session = session
    return pd, session


def _calls(session):
    return [
        (call.args[0], call.args[1].split("/", 3)[-1], call.kwargs)
        for call in session.request.call_args_list
    ]


@pytest.fixture(autouse=True)
def _no_env_key(monkeypatch):
    monkeypatch.delenv("PRIMEDELTA_API_KEY", raising=False)


@pytest.fixture
def no_sleep(monkeypatch):
    sleeps = []
    monkeypatch.setattr("time.sleep", sleeps.append)
    return sleeps


class TestRequest:
    def test_a_session_request_tops_up_this_wallet_without_an_api_key(self):
        pd, session = _pd_over_http([_Resp(401), _Resp(202, _drip())])

        drip = pd.request_testnet_funds(wait=False)

        (_, status_path, _), (method, path, kwargs) = _calls(session)
        assert status_path == "verification-status/"
        assert (method, path) == ("POST", "faucet/drips/")
        assert kwargs["json"] == {"address": WALLET}
        assert "X-API-Key" not in kwargs["headers"]
        assert kwargs["headers"]["X-CSRFToken"] == "tok"
        assert drip.id == 7
        assert drip.tier is FaucetTier.IDENTIFIED
        assert drip.amount == Decimal("0.8")
        assert drip.status is FaucetDripStatus.QUEUED

    def test_an_api_key_is_sent_as_a_header_and_skips_the_session_check(self):
        pd, session = _pd_over_http([_Resp(202, _drip(tier="API_KEY", address=OTHER))])

        drip = pd.request_testnet_funds(OTHER, api_key="pd_key", wait=False)

        ((method, path, kwargs),) = _calls(session)
        assert (method, path) == ("POST", "faucet/drips/")
        assert kwargs["json"] == {"address": OTHER}
        assert kwargs["headers"]["X-API-Key"] == "pd_key"
        assert drip.tier is FaucetTier.API_KEY

    def test_the_api_key_can_come_from_the_environment(self, monkeypatch):
        monkeypatch.setenv("PRIMEDELTA_API_KEY", "pd_env")
        pd, session = _pd_over_http([_Resp(202, _drip(tier="API_KEY"))])

        pd.request_testnet_funds(wait=False)

        ((_, _, kwargs),) = _calls(session)
        assert kwargs["headers"]["X-API-Key"] == "pd_env"

    def test_waits_until_the_drip_settles(self, no_sleep):
        pd, session = _pd_over_http(
            [
                _Resp(202, _drip(tier="API_KEY")),
                _Resp(200, _drip(status="SENT", tier="API_KEY", tx_hash="0xabc")),
                _Resp(200, _drip(status="CONFIRMED", tier="API_KEY", tx_hash="0xabc")),
            ]
        )

        drip = pd.request_testnet_funds(api_key="pd_key")

        assert drip.status is FaucetDripStatus.CONFIRMED
        assert drip.tx_hash == "0xabc"
        assert [path for _, path, _ in _calls(session)][1:] == [
            "faucet/drips/7/",
            "faucet/drips/7/",
        ]
        assert no_sleep == [2.0, 2.0]

    def test_returns_the_latest_state_when_the_wait_times_out(
        self, monkeypatch, no_sleep
    ):
        clock = [0.0, 1.0, 2.0]
        monkeypatch.setattr("time.monotonic", lambda: clock.pop(0) if clock else 200.0)
        pd, session = _pd_over_http(
            [
                _Resp(202, _drip(tier="API_KEY")),
                _Resp(200, _drip(status="SENT", tier="API_KEY", tx_hash="0xabc")),
            ]
        )

        drip = pd.request_testnet_funds(api_key="pd_key", timeout=120)

        assert drip.status is FaucetDripStatus.SENT
        assert session.request.call_count == 2

    def test_each_poll_has_a_short_timeout_within_the_deadline(
        self, monkeypatch, no_sleep
    ):
        clock = [0.0, 1.0, 115.0]
        monkeypatch.setattr("time.monotonic", lambda: clock.pop(0) if clock else 200.0)
        pd, session = _pd_over_http(
            [
                _Resp(202, _drip(tier="API_KEY")),
                _Resp(200, _drip(status="CONFIRMED", tier="API_KEY")),
            ]
        )

        pd.request_testnet_funds(api_key="pd_key", timeout=120)

        assert session.request.call_args.kwargs["timeout"] == 5.0

    def test_a_transient_poll_error_does_not_lose_the_drip(self, no_sleep):
        pd, _ = _pd_over_http(
            [
                _Resp(202, _drip(tier="API_KEY")),
                requests.ConnectionError("reset"),
                _Resp(502),
                _Resp(200, _drip(status="CONFIRMED", tier="API_KEY")),
            ]
        )

        drip = pd.request_testnet_funds(api_key="pd_key")

        assert drip.status is FaucetDripStatus.CONFIRMED

    def test_polls_that_keep_failing_return_the_queued_drip_at_the_deadline(
        self, monkeypatch, no_sleep
    ):
        clock = [0.0, 1.0, 2.0, 3.0, 4.0]
        monkeypatch.setattr("time.monotonic", lambda: clock.pop(0) if clock else 200.0)
        pd, session = _pd_over_http(
            [
                _Resp(202, _drip(tier="API_KEY")),
                requests.Timeout("slow"),
                requests.Timeout("slow"),
            ]
        )

        drip = pd.request_testnet_funds(api_key="pd_key", timeout=120)

        assert drip.id == 7
        assert drip.status is FaucetDripStatus.QUEUED
        assert session.request.call_count == 3

    def test_a_set_cancel_event_stops_the_wait(self, no_sleep):
        pd, session = _pd_over_http([_Resp(202, _drip(tier="API_KEY"))])
        cancel = threading.Event()
        cancel.set()

        drip = pd.request_testnet_funds(api_key="pd_key", cancel=cancel)

        assert drip.status is FaucetDripStatus.QUEUED
        assert session.request.call_count == 1
        assert no_sleep == []

    def test_an_empty_api_key_sends_none_even_with_the_env_key(self, monkeypatch):
        monkeypatch.setenv("PRIMEDELTA_API_KEY", "pd_env")
        pd, session = _pd_over_http([_Resp(401), _Resp(202, _drip())])

        pd.request_testnet_funds(api_key="", wait=False)

        assert "X-API-Key" not in _calls(session)[1][2]["headers"]

    def test_an_unknown_status_is_kept_raw(self):
        pd, _ = _pd_over_http([_Resp(202, _drip(status="NEW", tier="API_KEY"))])

        drip = pd.request_testnet_funds(api_key="pd_key", wait=False)

        assert drip.status is FaucetDripStatus.UNKNOWN
        assert drip.raw_status == "NEW"

    def test_rejects_a_bad_address_before_any_request(self):
        pd, session = _pd_over_http([])

        with pytest.raises(ValueError):
            pd.request_testnet_funds("0x1234", api_key="pd_key")

        session.request.assert_not_called()

    def test_is_refused_under_craft(self):
        pd, session = _pd_over_http([])

        with pytest.raises(CannotCraft):
            pd.craft(lambda: pd.request_testnet_funds(api_key="pd_key"))

        session.request.assert_not_called()

    def test_get_faucet_drip_reads_one_drip(self):
        pd, session = _pd_over_http([_Resp(200, _drip(status="CONFIRMED"))])

        drip = pd.get_faucet_drip(7)

        ((method, path, _),) = _calls(session)
        assert (method, path) == ("GET", "faucet/drips/7/")
        assert drip.status is FaucetDripStatus.CONFIRMED


class TestErrors:
    @pytest.mark.parametrize(
        "code",
        [
            "ADDRESS_COOLDOWN",
            "ACCOUNT_COOLDOWN",
            "IP_LIMIT",
            "DAILY_CAP",
            "FAUCET_EMPTY",
        ],
    )
    def test_limits_raise_a_cooldown_with_the_wait(self, code):
        pd, _ = _pd_over_http(
            [_Resp(429, {"errorCode": code, "retryAfterSeconds": 5400})]
        )

        with pytest.raises(FaucetCooldown) as excinfo:
            pd.request_testnet_funds(api_key="pd_key")

        assert excinfo.value.error_code == code
        assert excinfo.value.retry_after == 5400
        assert excinfo.value.message.endswith("retry in 1 h 30 min")

    @pytest.mark.parametrize(
        "status, code",
        [
            (401, "INVALID_API_KEY"),
            (403, "CAPTCHA_FAILED"),
            (403, "DID_REQUIRED"),
            (400, "CONTRACT_ADDRESS"),
            (409, "ALREADY_FUNDED"),
        ],
    )
    def test_refusals_raise_a_faucet_error_after_one_request(self, status, code):
        pd, session = _pd_over_http([_Resp(status, {"errorCode": code})])

        with pytest.raises(FaucetError) as excinfo:
            pd.request_testnet_funds(api_key="pd_key")

        assert not isinstance(excinfo.value, FaucetCooldown)
        assert excinfo.value.error_code == code
        assert excinfo.value.message
        assert session.request.call_count == 1

    def test_an_invalid_api_key_does_not_trigger_a_relogin(self):
        pd, _ = _pd_over_http([_Resp(401, {"errorCode": "INVALID_API_KEY"})])
        relogin = MagicMock()
        pd._primedelta_client.set_relogin(relogin)

        with pytest.raises(FaucetError):
            pd.request_testnet_funds(api_key="pd_bad")

        relogin.assert_not_called()

    def test_an_empty_faucet_without_a_wait_is_still_a_cooldown(self):
        pd, _ = _pd_over_http([_Resp(503, {"errorCode": "FAUCET_EMPTY"})])

        with pytest.raises(FaucetCooldown) as excinfo:
            pd.request_testnet_funds(api_key="pd_key")

        assert excinfo.value.retry_after is None
        assert excinfo.value.message == "the faucet is out of DEL for now"

    def test_a_missing_faucet_is_not_available(self):
        pd, _ = _pd_over_http([_Resp(404)])

        with pytest.raises(FaucetNotAvailable, match="disabled on this network"):
            pd.request_testnet_funds(api_key="pd_key")

    def test_a_bare_5xx_stays_a_backend_outage(self):
        pd, _ = _pd_over_http([_Resp(502)])

        with pytest.raises(BackendUnavailable):
            pd.request_testnet_funds(api_key="pd_key")

    def test_an_unrelated_error_code_is_not_rewrapped(self):
        pd, _ = _pd_over_http([_Resp(400, {"errorCode": "SOMETHING_ELSE"})])

        with pytest.raises(APIError) as excinfo:
            pd.request_testnet_funds(api_key="pd_key")

        assert not isinstance(excinfo.value, FaucetError)


@pytest.mark.parametrize(
    "seconds, text",
    [
        (0, "1 min"),
        (30, "1 min"),
        (600, "10 min"),
        (3600, "1 h"),
        (5400, "1 h 30 min"),
        (7170, "2 h"),
        (86399, "24 h"),
    ],
)
def test_wait_text_rounds_up_to_whole_minutes(seconds, text):
    assert _wait_text(seconds) == text
