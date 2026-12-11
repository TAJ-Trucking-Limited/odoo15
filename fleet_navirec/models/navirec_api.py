import logging
import re
import time
from urllib.parse import urljoin, urlparse

import requests

_logger = logging.getLogger(__name__)

DEFAULT_API_VERSION = "1.51.0"
DEFAULT_API_URL = "https://api.navirec.com/"
DEFAULT_USER_AGENT = "TajOdoo/1.0.0 (fleet_navirec)"


class NavirecAPIError(Exception):
    def __init__(self, message, status_code=None):
        super().__init__(message)
        self.status_code = status_code


class NavirecClient:
    def __init__(self, api_url=DEFAULT_API_URL, token=None, version=None,
                 user_agent=DEFAULT_USER_AGENT, timezone=None):
        self.api_url = (api_url or DEFAULT_API_URL).rstrip("/") + "/"
        self.token = token or ""
        self.version = version or DEFAULT_API_VERSION
        self.user_agent = user_agent
        self.timezone = timezone

    @property
    def headers(self):
        headers = {
            "Authorization": f"Token {self.token}",
            "Accept": f"application/json; version={self.version}",
            "User-Agent": self.user_agent,
        }
        if self.timezone:
            headers["Accept-Timezone"] = self.timezone
        return headers

    def _request(self, method, path, params=None):
        url = path if path.startswith("http") else self.api_url + path.lstrip("/")
        last_response = None
        for attempt in range(2):
            try:
                response = requests.request(
                    method, url, headers=self.headers, params=params, timeout=30
                )
                last_response = response
            except requests.RequestException as exc:
                raise NavirecAPIError(f"Navirec network error: {exc}") from exc

            if response.status_code == 429 and attempt == 0:
                try:
                    retry_after = float(
                        response.headers.get("Retry-After", "1") or 1
                    )
                except (TypeError, ValueError):
                    retry_after = 1.0
                time.sleep(max(retry_after, 0))
                continue

            if response.status_code in (401, 403):
                raise NavirecAPIError(
                    "Invalid token or missing permissions for %s (%s)"
                    % (urlparse(url).path or url, response.status_code),
                    status_code=response.status_code,
                )
            if response.status_code == 429:
                raise NavirecAPIError(
                    "Navirec rate limit exceeded after retry",
                    status_code=response.status_code,
                )
            if response.status_code >= 500:
                raise NavirecAPIError(
                    f"Navirec server error {response.status_code}: {response.text[:200]}",
                    status_code=response.status_code,
                )
            if response.status_code >= 400:
                raise NavirecAPIError(
                    f"Navirec API error {response.status_code}: {response.text[:200]}",
                    status_code=response.status_code,
                )
            try:
                response.json()
            except ValueError as exc:
                raise NavirecAPIError("Navirec returned invalid JSON") from exc
            return response

        raise NavirecAPIError(
            f"Navirec request failed: {getattr(last_response, 'status_code', 'unknown')}"
        )

    def get_vehicles(self):
        vehicles = []
        next_url = self.api_url + "vehicles/"
        params = {"ordering": "id", "page_size": 1000}
        while next_url:
            response = self._request("GET", next_url, params=params)
            data = response.json()
            if isinstance(data, list):
                vehicles.extend(data)
            elif isinstance(data, dict):
                vehicles.extend(data.get("results", []))
            else:
                raise NavirecAPIError("Unexpected vehicles payload")
            next_url = response.links.get("next", {}).get("url")
            params = None
        return vehicles

    def get_vehicle(self, vehicle_id):
        """Return one Navirec vehicle including status-display configuration."""
        response = self._request("GET", f"vehicles/{vehicle_id}/")
        data = response.json()
        if not isinstance(data, dict):
            raise NavirecAPIError("Unexpected vehicle payload")
        return data

    def get_areas(self, account_id=None):
        """Return active Navirec areas/POIs available to the integration user."""
        areas = []
        next_url = self.api_url + "areas/"
        params = {
            "ordering": "id",
            "page_size": 1000,
            "active": True,
        }
        if account_id:
            params["account"] = account_id
        while next_url:
            response = self._request("GET", next_url, params=params)
            data = response.json()
            if isinstance(data, list):
                areas.extend(data)
            elif isinstance(data, dict):
                areas.extend(data.get("results", []))
            else:
                raise NavirecAPIError("Unexpected areas payload")
            next_url = response.links.get("next", {}).get("url")
            params = None
        return areas

    def get_vehicle_events(
        self,
        account_id=None,
        vehicle_ids=None,
        time_gte=None,
        time_lte=None,
        page_size=1000,
    ):
        """Return bounded vehicle events using the safest documented scope.

        Navirec documents ``account`` as a supported filter for this endpoint.
        When an account is configured, prefer one account-scoped request and let
        the caller group/filter returned rows by their ``vehicle`` URL. This
        avoids the live API's ``vehicle could not be handled`` response observed
        with this integration token's vehicle filter.

        ``vehicle_ids`` remains a fallback only when no account is available.
        """
        params = {"ordering": "time", "page_size": page_size}
        if account_id:
            params["account"] = account_id
        elif vehicle_ids is not None:
            if isinstance(vehicle_ids, str):
                vehicle_ids = vehicle_ids.split(",")
            if not isinstance(vehicle_ids, (list, tuple, set)) or any(
                not isinstance(value, str) for value in vehicle_ids
            ):
                raise NavirecAPIError("Vehicle IDs must be strings")
            ids = list(dict.fromkeys(value.strip() for value in vehicle_ids if value.strip()))
            if not ids or any("," in value for value in ids):
                raise NavirecAPIError("Provide a non-empty list of individual vehicle IDs")
            params["vehicle" if len(ids) == 1 else "vehicles"] = ",".join(ids)
        else:
            raise NavirecAPIError("Vehicle events require an account or vehicle filter")
        if time_gte:
            params["time__gte"] = time_gte
        if time_lte:
            params["time__lte"] = time_lte
        events = []
        next_url = self.api_url + "vehicle_events/"
        visited = set()
        # Enrichment must not paginate without a bound inside a GPS cron.
        for _page in range(20):
            if next_url in visited:
                raise NavirecAPIError("Navirec repeated a vehicle-events pagination URL")
            visited.add(next_url)
            response = self._request("GET", next_url, params=params)
            data = response.json()
            rows = data if isinstance(data, list) else (
                data.get("results") if isinstance(data, dict) else None
            )
            if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
                raise NavirecAPIError("Unexpected vehicle events payload")
            events.extend(rows)
            next_link = response.links.get("next", {}).get("url")
            if not next_link:
                return events
            next_url = urljoin(next_url, next_link)
            parsed, origin = urlparse(next_url), urlparse(self.api_url)
            if (parsed.scheme, parsed.netloc) != (origin.scheme, origin.netloc):
                raise NavirecAPIError("Unsafe Navirec vehicle-events pagination URL")
            params = None
        raise NavirecAPIError("Navirec vehicle-events pagination limit reached")

    def get_trips(
        self,
        account_id=None,
        vehicle_ids=None,
        start_time_gte=None,
        end_time_lte=None,
        page_size=1000,
    ):
        """Return bounded Navirec trips for readable-location enrichment."""
        trips = []
        next_url = self.api_url + "trips/"
        params = {
            "ordering": "end_time",
            "page_size": page_size,
        }
        if account_id:
            params["account"] = account_id
        if vehicle_ids:
            if isinstance(vehicle_ids, str):
                params["vehicle"] = vehicle_ids
            else:
                params["vehicle__in"] = ",".join(filter(None, vehicle_ids))
        if start_time_gte:
            params["start_time__gte"] = start_time_gte
        if end_time_lte:
            params["end_time__lte"] = end_time_lte
        if not account_id and not vehicle_ids:
            raise NavirecAPIError("Trips require an account or vehicle filter")
        while next_url:
            response = self._request("GET", next_url, params=params)
            data = response.json()
            if isinstance(data, list):
                trips.extend(data)
            elif isinstance(data, dict):
                trips.extend(data.get("results", []))
            else:
                raise NavirecAPIError("Unexpected trips payload")
            next_url = response.links.get("next", {}).get("url")
            params = None
        return trips

    def get_last_vehicle_states(self, account_id=None, vehicle_id=None):
        states = []
        next_url = self.api_url + "last_vehicle_states/"
        params = {"page_size": 1000}
        if account_id:
            params["account"] = account_id
        if vehicle_id:
            params["vehicle"] = vehicle_id
        while next_url:
            response = self._request("GET", next_url, params=params)
            data = response.json()
            if isinstance(data, list):
                states.extend(data)
            elif isinstance(data, dict):
                states.extend(data.get("results", []))
            else:
                raise NavirecAPIError("Unexpected vehicle state payload")
            next_url = response.links.get("next", {}).get("url")
            params = None
        return states

    def test_connection(self):
        response = self._request("GET", "vehicles/", params={"page_size": 1})
        response.json()
        return True


def public_navirec_error(message):
    """Return an error safe to show in the UI. Query keys stay out of it."""
    text = re.sub(
        r"(?i)(key(?:\"?\s*[:=]\s*\"?))[^\s&,\"'}]+",
        r"\1redacted",
        str(message or ""),
    )
    return text[:300]


def vehicle_uuid_from_url(url):
    if not url:
        return False
    path = urlparse(url).path.rstrip("/")
    value = path.split("/")[-1] if path else ""
    return value or False
