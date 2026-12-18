from unittest import mock

import googlemaps
import pytest
from pydantic import SecretStr
from structlog.testing import capture_logs

from mitup_bot import timezone_api
from mitup_bot.config import GoogleApiConfig
from mitup_bot.exceptions import (
    GeocodeClientAlreadyInitializedError,
    GeocodeClientNotConfiguredError,
    IncorrectGeocodeKeyError,
    IncorrectKeyError,
    IncorrectTimezoneKeyError,
    TimezoneClientAlreadyInitializedError,
    TimezoneClientNotConfiguredError,
)
from mitup_bot.monitoring import Feature, MetricKey, MetricUnit
from mitup_bot.timezone_api import TimezoneLookupFailure
from tests.helpers.monitoring import MetricAssertions
from tests.helpers.types import StubMitupContext

CONFIG_GMAPS_KEYS: GoogleApiConfig = GoogleApiConfig(
    gmaps_geocode_key=SecretStr("geo_key"),
    gmaps_timezone_key=SecretStr("timezone_key"),
)

COORDIDATES_FROM_LOCATION = [{"geometry": {"location": {"lat": 40.7128, "lng": -74.0059}}}]


@pytest.fixture
def gmaps_client():
    with mock.patch("mitup_bot.timezone_api.googlemaps.Client") as client:
        yield client


@pytest.fixture
def geocode_client():
    with mock.patch("mitup_bot.timezone_api.geocode_client") as client_factory_mock:
        client_mock = mock.MagicMock()
        client_factory_mock.return_value = client_mock
        yield client_mock


@pytest.fixture
def timezone_client():
    with mock.patch("mitup_bot.timezone_api.timezone_client") as client_factory_mock:
        client_mock = mock.MagicMock()
        client_factory_mock.return_value = client_mock
        yield client_mock


@pytest.fixture(autouse=True)
def reset_clients():
    yield
    timezone_api.__geocode_client = None
    timezone_api.__timezone_client = None


async def assert_google_calls_recorded(context: StubMitupContext, metrics: MetricAssertions, times: int):
    """One fault sample per Google round-trip, and no timing series for the edge.

    The Google edge declares no `time_metric`; the round-trip's `duration_ms` rides its
    `Google API call` line, which `tests/monitoring/test_outbound.py` pins once for every edge.
    """
    await context.metrics.flush()

    metrics.assert_emitted(name="GoogleApiFault", value=0, times=times)
    metrics.assert_not_emitted(name="GoogleApiTime")


def test_configure_fails_with_incorrect_keys(gmaps_client):
    gmaps_client.side_effect = ValueError

    with capture_logs() as logs, pytest.raises(IncorrectKeyError):
        timezone_api.configure(CONFIG_GMAPS_KEYS)

    # The rejection aborts startup, and a traceback naming googlemaps does not name the setting.
    refusal = next(entry for entry in logs if entry["event"] == "Could not configure the Google api clients")
    assert refusal["log_level"] == "error"
    assert refusal["reason"] == "api_key_rejected"
    assert refusal["geocode_key_configured"] is True
    assert refusal["timezone_key_configured"] is True


def test_configure_records_which_google_features_have_keys(gmaps_client):
    with capture_logs() as logs:
        timezone_api.configure(CONFIG_GMAPS_KEYS)

    configured = next(entry for entry in logs if entry["event"] == "Configured the Google api clients")
    assert configured["geocode_key_configured"] is True
    assert configured["timezone_key_configured"] is True
    # Presence only: the keys are billed credentials.
    assert "geo_key" not in str(logs)


def test_configure_with_already_initializated_geocode_client(gmaps_client):
    timezone_api.configure(CONFIG_GMAPS_KEYS)

    with pytest.raises(GeocodeClientAlreadyInitializedError):
        timezone_api.configure(CONFIG_GMAPS_KEYS)


def test_configure_with_already_initializated_timezone_client(gmaps_client):
    timezone_api.configure(CONFIG_GMAPS_KEYS)

    with pytest.raises(GeocodeClientAlreadyInitializedError):
        with pytest.raises(TimezoneClientAlreadyInitializedError):
            timezone_api.configure(CONFIG_GMAPS_KEYS)


def test_configure_success(gmaps_client):
    timezone_api.configure(CONFIG_GMAPS_KEYS)

    gmaps_client.call_args_list[0].assert_called_with(key="geo_key")
    gmaps_client.call_args_list[1].assert_called_with(key="timezone_key")


async def test_get_timezone_by_address_success(
    geocode_client,
    timezone_client,
    caplog: pytest.LogCaptureFixture,
    context: StubMitupContext,
    metrics: MetricAssertions,
):
    geocode_client.geocode.return_value = COORDIDATES_FROM_LOCATION
    timezone_client.timezone.return_value = {"status": "OK", "timeZoneId": "America/New_York"}

    timezone = await timezone_api.get_timezone_by_address("New York", context)

    geocode_client.geocode.assert_called_once_with("New York")
    timezone_client.timezone.assert_called_once_with(
        (
            COORDIDATES_FROM_LOCATION[0]["geometry"]["location"]["lat"],
            COORDIDATES_FROM_LOCATION[0]["geometry"]["location"]["lng"],
        )
    )
    assert timezone == "America/New_York"
    # The two round-trips log at INFO; a resolved address must produce no warning.
    assert [record for record in caplog.records if record.levelname == "WARNING"] == []

    await assert_google_calls_recorded(context, metrics, times=2)


async def test_get_timezone_by_address_raises_with_missing_geocode_client(context: StubMitupContext):
    with pytest.raises(GeocodeClientNotConfiguredError):
        await timezone_api.get_timezone_by_address("New York", context)


async def test_get_timezone_by_address_raises_with_missing_timezone_client(
    geocode_client, context: StubMitupContext, metrics: MetricAssertions
):
    geocode_client.geocode.return_value = COORDIDATES_FROM_LOCATION

    with pytest.raises(TimezoneClientNotConfiguredError):
        await timezone_api.get_timezone_by_address("New York", context)

    geocode_client.geocode.assert_called_once_with("New York")

    await assert_google_calls_recorded(context, metrics, times=1)


async def test_get_timezone_by_address_returns_none_when_geocode_finds_nothing(
    timezone_client, geocode_client, context: StubMitupContext, metrics: MetricAssertions
):
    """Text that Google cannot geocode is a user-input problem: None, so callers can re-prompt."""
    geocode_client.geocode.return_value = []

    assert await timezone_api.get_timezone_by_address("Hii", context) is TimezoneLookupFailure.ADDRESS_NOT_GEOCODED

    timezone_client.timezone.assert_not_called()
    await context.metrics.flush()
    metrics.assert_emitted(
        name=MetricKey.ERROR,
        dimensions={"Feature": str(Feature.SET_TIMEZONE)},
        properties={"reason": "invalid_google_geocode_response"},
        value=1,
        unit=MetricUnit.COUNT,
    )


async def test_get_timezone_by_location_success(
    timezone_client: mock.MagicMock, context: StubMitupContext, metrics: MetricAssertions
):
    timezone_client.timezone.return_value = {
        "dstOffset": 0,
        "rawOffset": -28800,
        "status": "OK",
        "timeZoneId": "America/Los_Angeles",
        "timeZoneName": "Pacific Standard Time",
    }

    timezone = await timezone_api.get_timezone_by_location(34.0522, -118.2437, context)

    assert timezone == "America/Los_Angeles"

    await assert_google_calls_recorded(context, metrics, times=1)


async def test_get_timezone_by_location_raises_with_missing_timezone_client(context: StubMitupContext):
    with pytest.raises(TimezoneClientNotConfiguredError):
        await timezone_api.get_timezone_by_location(34.0522, -118.2437, context)


async def test_get_timezone_by_location_raise_incorrect_timezone_key_error(timezone_client, context: StubMitupContext):
    error = googlemaps.exceptions.ApiError(404)
    timezone_client.timezone.side_effect = error

    with capture_logs() as logs:
        with pytest.raises(IncorrectTimezoneKeyError):
            await timezone_api.get_timezone_by_location(34.0522, -118.2437, context)

    # The Google response detail is preserved in a log line — the raised error alone reads as a
    # key problem even when the cause is quota/auth/upstream.
    warnings = [entry for entry in logs if entry["event"] == "Google timezone API call failed"]
    assert len(warnings) == 1
    assert warnings[0]["log_level"] == "warning"
    assert warnings[0]["exc_info"] is error


async def test_get_coordinates_raise_incorrect_geocode_key_error(geocode_client, context: StubMitupContext):
    error = googlemaps.exceptions.ApiError(404)
    geocode_client.geocode.side_effect = error

    with capture_logs() as logs:
        with pytest.raises(IncorrectGeocodeKeyError):
            await timezone_api.get_coordinates("New York", context)

    warnings = [entry for entry in logs if entry["event"] == "Google geocode API call failed"]
    assert len(warnings) == 1
    assert warnings[0]["log_level"] == "warning"
    assert warnings[0]["exc_info"] is error


async def test_get_timezone_by_location_names_coordinates_without_timezone_on_zero_results(
    timezone_client: mock.MagicMock, context: StubMitupContext, metrics: MetricAssertions
):
    """Google answers ZERO_RESULTS for open water: the user's pick, so they are asked again."""
    timezone_client.timezone.return_value = {"status": "ZERO_RESULTS"}

    assert (
        await timezone_api.get_timezone_by_location(0.68, 0.0, context)
        is TimezoneLookupFailure.COORDINATES_WITHOUT_TIMEZONE
    )

    await context.metrics.flush()
    metrics.assert_emitted(
        name=MetricKey.ERROR,
        dimensions={"Feature": str(Feature.SET_TIMEZONE)},
        properties={"reason": "coordinates_without_timezone"},
        value=1,
        unit=MetricUnit.COUNT,
        times=1,
    )


@pytest.mark.parametrize(
    "response, error_fields, error_types",
    [
        pytest.param({"status": "OK"}, ["OK.timeZoneId"], ["missing"], id="ok_without_id"),
        pytest.param(
            {"status": "OK", "timeZoneId": "Mars/Olympus_Mons"}, ["OK.timeZoneId"], ["value_error"], id="unknown_zone"
        ),
        pytest.param({"status": "OK", "timeZoneId": ""}, ["OK.timeZoneId"], ["value_error"], id="empty_id"),
        pytest.param({"status": "OK", "timeZoneId": "a" * 300}, ["OK.timeZoneId"], ["value_error"], id="long_id"),
        pytest.param({"status": "OK", "timeZoneId": None}, ["OK.timeZoneId"], ["string_type"], id="non_string_id"),
        pytest.param({"timeZoneId": "Europe/Madrid"}, [""], ["union_tag_not_found"], id="missing_status"),
        pytest.param({"status": "INVALID_REQUEST"}, [""], ["union_tag_invalid"], id="unexpected_status"),
        pytest.param(
            {"status": None, "timeZoneId": "Europe/Madrid"}, [""], ["union_tag_invalid"], id="non_string_status"
        ),
        pytest.param(None, [""], ["model_attributes_type"], id="no_body"),
    ],
)
async def test_get_timezone_by_location_names_an_unreadable_response_unusable(
    response: object,
    error_fields: list[str],
    error_types: list[str],
    timezone_client: mock.MagicMock,
    context: StubMitupContext,
    metrics: MetricAssertions,
):
    """A body that names no zone this system knows comes back as a failure, never as an id."""
    timezone_client.timezone.return_value = response

    with capture_logs() as logs:
        failure = await timezone_api.get_timezone_by_location(34.0522, -118.2437, context)

    assert failure is TimezoneLookupFailure.TIMEZONE_RESPONSE_UNUSABLE
    # The type tells an unknown zone apart from a missing id, which share the path.
    parse_failures = [entry for entry in logs if entry["event"] == "Google response could not be parsed"]
    assert len(parse_failures) == 1
    assert parse_failures[0]["log_level"] == "warning"
    assert parse_failures[0]["api_method"] == "timezone"
    assert parse_failures[0]["reason"] == "schema_mismatch"
    assert parse_failures[0]["error_fields"] == error_fields
    assert parse_failures[0]["error_types"] == error_types

    await context.metrics.flush()
    metrics.assert_emitted(
        name=MetricKey.ERROR,
        dimensions={"Feature": str(Feature.SET_TIMEZONE)},
        properties={"reason": "timezone_response_unusable"},
        value=1,
        unit=MetricUnit.COUNT,
        times=1,
    )


async def test_get_coordinates_raises_with_missing_geocode_client(context: StubMitupContext):
    with pytest.raises(GeocodeClientNotConfiguredError):
        await timezone_api.get_coordinates("New York", context)


async def test_get_coordinates_returns_none_when_no_results(
    geocode_client, context: StubMitupContext, metrics: MetricAssertions
):
    geocode_client.geocode.return_value = []

    assert await timezone_api.get_coordinates("Invalid address", context) is TimezoneLookupFailure.ADDRESS_NOT_GEOCODED

    await context.metrics.flush()
    metrics.assert_emitted(
        name=MetricKey.ERROR,
        dimensions={"Feature": str(Feature.SET_TIMEZONE)},
        properties={"reason": "invalid_google_geocode_response"},
        value=1,
        unit=MetricUnit.COUNT,
    )


async def test_get_coordinates_returns_none_when_response_shape_is_unparseable(
    geocode_client, context: StubMitupContext, metrics: MetricAssertions
):
    geocode_client.geocode.return_value = [{"geometry": {"location": {"lat": "not-a-number"}}}]

    assert await timezone_api.get_coordinates("New York", context) is TimezoneLookupFailure.GEOCODE_RESPONSE_UNUSABLE

    await context.metrics.flush()
    metrics.assert_emitted(
        name=MetricKey.ERROR,
        dimensions={"Feature": str(Feature.SET_TIMEZONE)},
        properties={"reason": "invalid_google_geocode_response"},
        value=1,
        unit=MetricUnit.COUNT,
    )


# ---------------------------------------------------------------------------
# Direct accessor functions raise when not configured
# ---------------------------------------------------------------------------


def test_geocode_client_raises_when_not_configured():
    """geocode_client() raises GeocodeClientNotConfiguredError when configure() was never called."""
    # reset_clients autouse fixture guarantees __geocode_client is None here.
    with pytest.raises(GeocodeClientNotConfiguredError):
        timezone_api.geocode_client()


def test_geocode_client_returns_client_when_configured(gmaps_client):
    """geocode_client() returns the configured client (exercises the return path at line 40)."""
    timezone_api.configure(CONFIG_GMAPS_KEYS)

    client = timezone_api.geocode_client()

    assert client is not None


def test_timezone_client_raises_when_not_configured():
    """timezone_client() raises TimezoneClientNotConfiguredError when configure() was never called."""
    # reset_clients autouse fixture guarantees __timezone_client is None here.
    with pytest.raises(TimezoneClientNotConfiguredError):
        timezone_api.timezone_client()


def test_timezone_client_returns_client_when_configured(gmaps_client):
    """timezone_client() returns the configured client (exercises the return path at line 46)."""
    timezone_api.configure(CONFIG_GMAPS_KEYS)

    client = timezone_api.timezone_client()

    assert client is not None


def test_configure_raises_timezone_already_initialized_when_only_timezone_client_set(gmaps_client):
    """configure() raises TimezoneClientAlreadyInitializedError when __timezone_client is already
    set but __geocode_client is still None.

    This exercises the branch at line 62 of timezone_api.py which is only reachable when
    __geocode_client is falsy and __timezone_client is truthy.
    """
    # Inject a pre-existing timezone client while leaving geocode client as None.
    timezone_api.__timezone_client = mock.MagicMock()

    with pytest.raises(TimezoneClientAlreadyInitializedError):
        timezone_api.configure(CONFIG_GMAPS_KEYS)
