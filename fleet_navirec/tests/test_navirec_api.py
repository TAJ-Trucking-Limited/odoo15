from unittest.mock import Mock, patch

from odoo.tests import tagged
from odoo.tests.common import TransactionCase

from ..models import navirec_api
from ..models.navirec_api import (
    NavirecAPIError,
    NavirecClient,
    vehicle_uuid_from_url,
)


@tagged("post_install", "-at_install")
class TestNavirecAPI(TransactionCase):

    def _response(
        self,
        payload=None,
        status=200,
        links=None,
        headers=None,
        text="",
        invalid_json=False,
    ):
        response = Mock()
        response.status_code = status
        response.links = links or {}
        response.headers = headers or {}
        response.text = text
        if invalid_json:
            response.json.side_effect = ValueError("bad json")
        else:
            response.json.return_value = payload
        return response

    def test_headers_include_auth_version_agent_and_timezone(self):
        client = NavirecClient(
            token="secret",
            version="1.51.0",
            timezone="Africa/Dar_es_Salaam",
        )
        self.assertEqual(client.headers["Authorization"], "Token secret")
        self.assertIn("version=1.51.0", client.headers["Accept"])
        self.assertEqual(
            client.headers["User-Agent"],
            "TajOdoo/1.0.0 (fleet_navirec)",
        )
        self.assertEqual(
            client.headers["Accept-Timezone"],
            "Africa/Dar_es_Salaam",
        )

    def test_get_vehicles_follows_link_pagination(self):
        page_1 = self._response(
            [{"id": "one", "registration": "T000AAA"}],
            links={"next": {"url": "https://api.navirec.com/vehicles/?page=2"}},
        )
        page_2 = self._response(
            [{"id": "two", "registration": "T000BBB"}]
        )
        with patch.object(
            navirec_api.requests,
            "request",
            side_effect=[page_1, page_2],
        ) as request:
            vehicles = NavirecClient(token="x").get_vehicles()

        self.assertEqual([item["id"] for item in vehicles], ["one", "two"])
        self.assertEqual(request.call_count, 2)
        self.assertEqual(
            request.call_args_list[0].kwargs["params"],
            {"ordering": "id", "page_size": 1000},
        )
        self.assertIsNone(request.call_args_list[1].kwargs["params"])

    def test_get_vehicle_returns_status_configuration(self):
        response = self._response({
            "id": "11111111-1111-4111-8111-111111111111",
            "registration": "T000AAA",
            "error_state_threshold": "02:00:00",
            "switched_by_ignition": True,
        })
        with patch.object(
            navirec_api.requests, "request", return_value=response
        ) as request:
            vehicle = NavirecClient(token="x").get_vehicle(
                "11111111-1111-4111-8111-111111111111"
            )

        self.assertEqual(vehicle["error_state_threshold"], "02:00:00")
        self.assertTrue(vehicle["switched_by_ignition"])
        self.assertTrue(
            request.call_args.args[1].endswith(
                "/vehicles/11111111-1111-4111-8111-111111111111/"
            )
        )

    def test_invalid_json_is_wrapped(self):
        response = self._response(invalid_json=True)
        with patch.object(
            navirec_api.requests, "request", return_value=response
        ):
            with self.assertRaisesRegex(
                NavirecAPIError, "invalid JSON"
            ):
                NavirecClient(token="x").test_connection()

    def test_401_is_wrapped(self):
        response = self._response(status=401, payload={})
        with patch.object(
            navirec_api.requests, "request", return_value=response
        ):
            with self.assertRaisesRegex(
                NavirecAPIError, "Invalid token"
            ):
                NavirecClient(token="bad").test_connection()

    def test_429_retries_once(self):
        limited = self._response(
            status=429,
            payload={},
            headers={"Retry-After": "0"},
        )
        success = self._response(payload=[])
        with (
            patch.object(
                navirec_api.requests,
                "request",
                side_effect=[limited, success],
            ) as request,
            patch.object(navirec_api.time, "sleep") as sleep,
        ):
            self.assertTrue(NavirecClient(token="x").test_connection())

        self.assertEqual(request.call_count, 2)
        sleep.assert_called_once_with(0.0)

    def test_repeated_429_raises(self):
        limited_1 = self._response(
            status=429, payload={}, headers={"Retry-After": "0"}
        )
        limited_2 = self._response(status=429, payload={})
        with (
            patch.object(
                navirec_api.requests,
                "request",
                side_effect=[limited_1, limited_2],
            ),
            patch.object(navirec_api.time, "sleep"),
        ):
            with self.assertRaisesRegex(
                NavirecAPIError, "rate limit exceeded"
            ):
                NavirecClient(token="x").test_connection()

    def test_get_areas_follows_pagination_and_filters_active_account(self):
        page_1 = self._response(
            [{"id": "area-one", "name": "Depot"}],
            links={"next": {"url": "https://api.navirec.com/areas/?page=2"}},
        )
        page_2 = self._response([
            {"id": "area-two", "name": "Border"},
        ])
        with patch.object(
            navirec_api.requests,
            "request",
            side_effect=[page_1, page_2],
        ) as request:
            areas = NavirecClient(token="x").get_areas(account_id="acct")

        self.assertEqual([item["id"] for item in areas], ["area-one", "area-two"])
        self.assertEqual(request.call_count, 2)
        self.assertEqual(
            request.call_args_list[0].kwargs["params"],
            {
                "ordering": "id",
                "page_size": 1000,
                "active": True,
                "account": "acct",
            },
        )
        self.assertIsNone(request.call_args_list[1].kwargs["params"])

    def test_get_vehicle_events_uses_bounded_filters_and_pagination(self):
        page_1 = self._response(
            [{"id": "event-one", "address": "Itezi, Mbeya"}],
            links={
                "next": {
                    "url": "https://api.navirec.com/vehicle_events/?cursor=next"
                }
            },
        )
        page_2 = self._response([
            {"id": "event-two", "address": "Mbeya, Tanzania"},
        ])
        with patch.object(
            navirec_api.requests,
            "request",
            side_effect=[page_1, page_2],
        ) as request:
            events = NavirecClient(token="x").get_vehicle_events(
                account_id="acct",
                vehicle_ids=["one", "two"],
                time_gte="2026-09-25T00:00:00Z",
                time_lte="2026-09-25T23:59:59Z",
            )

        self.assertEqual([item["id"] for item in events], ["event-one", "event-two"])
        self.assertEqual(request.call_count, 2)
        self.assertEqual(
            request.call_args_list[0].kwargs["params"],
            {
                "ordering": "time",
                "page_size": 1000,
                "account": "acct",
                "time__gte": "2026-09-25T00:00:00Z",
                "time__lte": "2026-09-25T23:59:59Z",
            },
        )
        self.assertIsNone(request.call_args_list[1].kwargs["params"])

    def test_get_vehicle_events_prefers_account_over_single_vehicle_filter(self):
        response = self._response([])
        with patch.object(
            navirec_api.requests, "request", return_value=response
        ) as request:
            NavirecClient(token="x").get_vehicle_events(
                account_id="acct",
                vehicle_ids=["54c0b29b-2535-4a47-9165-f7d83fb582b8"],
                time_gte="2026-09-25T00:00:00Z",
            )

        params = request.call_args.kwargs["params"]
        self.assertEqual(params["account"], "acct")
        self.assertNotIn("vehicle", params)
        self.assertNotIn("vehicles", params)

    def test_get_vehicle_events_requires_filter(self):
        with self.assertRaisesRegex(NavirecAPIError, "require an account or vehicle"):
            NavirecClient(token="x").get_vehicle_events(
                time_gte="2026-09-25T00:00:00Z"
            )

    def test_get_trips_uses_bounded_vehicle_filters_and_pagination(self):
        page_1 = self._response(
            [{"id": "trip-one", "end_address": "Itezi, Mbeya"}],
            links={
                "next": {"url": "https://api.navirec.com/trips/?cursor=next"}
            },
        )
        page_2 = self._response([
            {"id": "trip-two", "end_address": "Mbeya, Tanzania"},
        ])
        with patch.object(
            navirec_api.requests,
            "request",
            side_effect=[page_1, page_2],
        ) as request:
            trips = NavirecClient(token="x").get_trips(
                account_id="acct",
                vehicle_ids=["one", "two"],
                start_time_gte="2026-08-25T00:00:00Z",
                end_time_lte="2026-09-25T23:59:59Z",
            )

        self.assertEqual([item["id"] for item in trips], ["trip-one", "trip-two"])
        self.assertEqual(request.call_count, 2)
        self.assertEqual(
            request.call_args_list[0].kwargs["params"],
            {
                "ordering": "end_time",
                "page_size": 1000,
                "account": "acct",
                "vehicle__in": "one,two",
                "start_time__gte": "2026-08-25T00:00:00Z",
                "end_time__lte": "2026-09-25T23:59:59Z",
            },
        )
        self.assertIsNone(request.call_args_list[1].kwargs["params"])

    def test_get_trips_requires_filter(self):
        with self.assertRaisesRegex(NavirecAPIError, "require an account or vehicle"):
            NavirecClient(token="x").get_trips(
                start_time_gte="2026-08-25T00:00:00Z"
            )

    def test_last_vehicle_states_follows_pagination(self):
        page_1 = self._response(
            [{"vehicle": "https://api.navirec.com/vehicles/one/"}],
            links={
                "next": {
                    "url": "https://api.navirec.com/last_vehicle_states/?page=2"
                }
            },
        )
        page_2 = self._response(
            [{"vehicle": "https://api.navirec.com/vehicles/two/"}]
        )
        with patch.object(
            navirec_api.requests,
            "request",
            side_effect=[page_1, page_2],
        ):
            states = NavirecClient(token="x").get_last_vehicle_states(
                account_id="acct"
            )
        self.assertEqual(len(states), 2)

    def test_vehicle_uuid_from_url(self):
        self.assertEqual(
            vehicle_uuid_from_url(
                "https://api.navirec.com/vehicles/"
                "11111111-1111-4111-8111-111111111111/"
            ),
            "11111111-1111-4111-8111-111111111111",
        )
        self.assertFalse(vehicle_uuid_from_url(""))

    USER_ID = "11111111-1111-4111-8111-111111111111"
    OTHER_USER_ID = "22222222-2222-4222-8222-222222222222"

    def test_public_navirec_error_redacts_key(self):
        text = navirec_api.public_navirec_error(
            "request failed key=account-key&latitude=1"
        )
        self.assertNotIn("account-key", text)
        self.assertIn("redacted", text)

    def test_events_account_scope_avoids_live_vehicle_filter_rejection(self):
        ids = [self.USER_ID, self.OTHER_USER_ID]
        def server_contract(method, url, **kwargs):
            params = kwargs["params"]
            self.assertEqual(params.get("account"), "acct")
            self.assertNotIn("vehicle", params)
            self.assertNotIn("vehicles", params)
            return self._response([])
        with patch.object(navirec_api.requests, "request", side_effect=server_contract) as request:
            self.assertEqual(
                NavirecClient(token="x").get_vehicle_events(
                    account_id="acct", vehicle_ids=ids
                ),
                [],
            )
        self.assertEqual(request.call_count, 1)

    def test_events_vehicle_scope_remains_fallback_without_account(self):
        with patch.object(navirec_api.requests, "request", return_value=self._response([])) as request:
            NavirecClient(token="x").get_vehicle_events(
                vehicle_ids=[" " + self.USER_ID, self.USER_ID]
            )
        self.assertEqual(request.call_args.kwargs["params"]["vehicle"], self.USER_ID)
        self.assertNotIn("vehicles", request.call_args.kwargs["params"])
        self.assertNotIn("account", request.call_args.kwargs["params"])

    def test_events_account_scope_without_vehicle_list(self):
        with patch.object(navirec_api.requests, "request", return_value=self._response([])) as request:
            NavirecClient(token="x").get_vehicle_events(account_id="acct")
        self.assertEqual(request.call_args.kwargs["params"]["account"], "acct")
        self.assertNotIn("vehicle", request.call_args.kwargs["params"])
        self.assertNotIn("vehicles", request.call_args.kwargs["params"])

    def test_events_invalid_vehicle_fallback_is_rejected_without_account(self):
        for value in ([], [" "], [None], 42, {"id": "one"}, ["one,two"]):
            with self.subTest(value=value):
                with patch.object(navirec_api.requests, "request") as request:
                    with self.assertRaises(NavirecAPIError):
                        NavirecClient(token="x").get_vehicle_events(vehicle_ids=value)
                request.assert_not_called()

    def test_events_account_scope_does_not_depend_on_vehicle_filter_shape(self):
        with patch.object(
            navirec_api.requests, "request", return_value=self._response([])
        ) as request:
            NavirecClient(token="x").get_vehicle_events(
                account_id="acct", vehicle_ids=["value server rejects in vehicle filter"]
            )
        params = request.call_args.kwargs["params"]
        self.assertEqual(params["account"], "acct")
        self.assertNotIn("vehicle", params)
        self.assertNotIn("vehicles", params)

    def test_events_rejects_malformed_results(self):
        for payload in ({"results": None}, {"results": {}}, [None], "invalid"):
            with self.subTest(payload=payload):
                with patch.object(navirec_api.requests, "request", return_value=self._response(payload)):
                    with self.assertRaisesRegex(NavirecAPIError, "Unexpected vehicle events"):
                        NavirecClient(token="x").get_vehicle_events(vehicle_ids=[self.USER_ID])

    def test_events_pagination_stays_on_navirec_origin(self):
        response = self._response([], links={"next": {"url": "https://other.invalid/events/"}})
        with patch.object(navirec_api.requests, "request", return_value=response) as request:
            with self.assertRaisesRegex(NavirecAPIError, "Unsafe"):
                NavirecClient(token="x").get_vehicle_events(vehicle_ids=[self.USER_ID])
        self.assertEqual(request.call_count, 1)

    def test_events_repeated_pagination_url_stops(self):
        response = self._response([], links={"next": {"url": "https://api.navirec.com/vehicle_events/"}})
        with patch.object(navirec_api.requests, "request", return_value=response) as request:
            with self.assertRaisesRegex(NavirecAPIError, "repeated"):
                NavirecClient(token="x").get_vehicle_events(vehicle_ids=[self.USER_ID])
        self.assertEqual(request.call_count, 1)

    def test_events_pagination_has_a_hard_limit(self):
        counter = iter(range(30))
        def page(*args, **kwargs):
            return self._response([], links={"next": {"url": "https://api.navirec.com/vehicle_events/?page=%s" % next(counter)}})
        with patch.object(navirec_api.requests, "request", side_effect=page) as request:
            with self.assertRaisesRegex(NavirecAPIError, "limit reached"):
                NavirecClient(token="x").get_vehicle_events(vehicle_ids=[self.USER_ID])
        self.assertEqual(request.call_count, 20)

    def test_events_relative_pagination_keeps_the_events_endpoint(self):
        pages = [self._response([], links={"next": {"url": "?cursor=two"}}), self._response([])]
        with patch.object(navirec_api.requests, "request", side_effect=pages) as request:
            self.assertEqual(NavirecClient(token="x").get_vehicle_events(vehicle_ids=[self.USER_ID]), [])
        self.assertEqual(request.call_args_list[1].args[1], "https://api.navirec.com/vehicle_events/?cursor=two")
        self.assertIsNone(request.call_args_list[1].kwargs["params"])
