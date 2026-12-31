"""Google Maps Platform integration: Places API (New), Routes API, and Route Matrix API.

All API calls are executed server-side so GOOGLE_MAPS_API_KEY is never exposed to clients.
Road travel distances and ETAs are never substituted with straight-line estimates.
"""

from __future__ import annotations
import json
import os
import urllib.error
import urllib.request
from typing import Any


class MapsServiceError(RuntimeError):
    """Raised when Google Maps Platform is unconfigured or returns an error."""

    def __init__(self, message: str, status_code: int = 502):
        super().__init__(message)
        self.status_code = status_code


def _has_google_key() -> bool:
    return bool(os.getenv("GOOGLE_MAPS_API_KEY", "").strip())


def _api_key() -> str:
    key = os.getenv("GOOGLE_MAPS_API_KEY", "").strip()
    if not key:
        raise MapsServiceError(
            "GOOGLE_MAPS_API_KEY is not configured on the server.", status_code=503
        )
    return key


def _get_json(url: str, timeout: int = 15) -> Any:
    req = urllib.request.Request(
        url, method="GET", headers={"User-Agent": "RescueNet/3.0"}
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
            return json.loads(raw) if raw else {}
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
        raise MapsServiceError(f"Free routing/maps request failed: {exc}", status_code=502) from exc


def _post_json(url: str, payload: dict[str, Any], field_mask: str, timeout: int = 15) -> Any:
    key = _api_key()
    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "X-Goog-Api-Key": key,
            "X-Goog-FieldMask": field_mask,
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
            return json.loads(raw) if raw else {}
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="ignore")
        raise MapsServiceError(
            f"Google Maps API error ({exc.code}): {detail[:240] or exc.reason}",
            status_code=502,
        ) from exc
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
        raise MapsServiceError(
            f"Google Maps API request failed: {exc}", status_code=502
        ) from exc


def decode_polyline(encoded: str) -> list[list[float]]:
    """Decode a Google encoded polyline string into [[lat, lon], ...] coordinates."""
    if not encoded:
        return []
    coords: list[list[float]] = []
    index = 0
    lat = 0
    lng = 0
    length = len(encoded)
    while index < length:
        for is_lng in (False, True):
            shift = 0
            result = 0
            while index < length:
                b = ord(encoded[index]) - 63
                index += 1
                result |= (b & 0x1F) << shift
                shift += 5
                if b < 0x20:
                    break
            delta = ~(result >> 1) if (result & 1) else (result >> 1)
            if is_lng:
                lng += delta
            else:
                lat += delta
        coords.append([lat / 1e5, lng / 1e5])
    return coords


def _parse_duration_seconds(duration_str: str | None) -> int:
    if not duration_str:
        return 0
    s = str(duration_str).strip()
    if s.endswith("s"):
        s = s[:-1]
    return int(round(float(s)))


def find_nearby_hospitals(
    lat: float, lon: float, radius_m: int = 10000, max_results: int = 8
) -> list[dict[str, Any]]:
    """Discover nearby hospitals via Google Places API, or free OpenStreetMap Overpass API if no key is set."""
    if not _has_google_key():
        return _find_nearby_hospitals_osm(lat, lon, radius_m=radius_m, max_results=max_results)
    url = "https://places.googleapis.com/v1/places:searchNearby"
    payload = {
        "includedTypes": ["hospital"],
        "maxResultCount": max(1, min(20, int(max_results))),
        "rankPreference": "DISTANCE",
        "locationRestriction": {
            "circle": {
                "center": {"latitude": lat, "longitude": lon},
                "radius": float(max(500, min(50000, radius_m))),
            }
        },
    }
    mask = (
        "places.id,places.displayName,places.formattedAddress,"
        "places.location,places.rating,places.nationalPhoneNumber"
    )
    data = _post_json(url, payload, mask)
    hospitals: list[dict[str, Any]] = []
    for p in data.get("places", []):
        loc = p.get("location") or {}
        if loc.get("latitude") is None or loc.get("longitude") is None:
            continue
        hospitals.append(
            {
                "place_id": p.get("id", ""),
                "name": (p.get("displayName") or {}).get("text", "Hospital"),
                "address": p.get("formattedAddress", ""),
                "lat": float(loc["latitude"]),
                "lon": float(loc["longitude"]),
                "rating": p.get("rating"),
                "phone": p.get("nationalPhoneNumber", ""),
            }
        )
    return hospitals


def _find_nearby_hospitals_osm(
    lat: float, lon: float, radius_m: int = 10000, max_results: int = 8
) -> list[dict[str, Any]]:
    """Free OpenStreetMap Overpass API hospital lookup (falls back to local Bhilai/Durg DB if Overpass is busy)."""
    import urllib.parse
    from . import db_models

    r = max(500, min(50000, int(radius_m)))
    query = f'[out:json][timeout:10];(node["amenity"="hospital"](around:{r},{lat},{lon});way["amenity"="hospital"](around:{r},{lat},{lon}););out center {int(max_results)};'
    try:
        data = _get_json(
            "https://overpass-api.de/api/interpreter?data=" + urllib.parse.quote(query),
            timeout=12,
        )
        hospitals: list[dict[str, Any]] = []
        for el in data.get("elements", []):
            tags = el.get("tags") or {}
            name = tags.get("name")
            if not name:
                continue
            center = el.get("center") or el
            hlat, hlon = center.get("lat"), center.get("lon")
            if hlat is None or hlon is None:
                continue
            hospitals.append(
                {
                    "place_id": f"osm-{el.get('id', '')}",
                    "name": name,
                    "address": tags.get("addr:full") or tags.get("addr:street") or "Bhilai-Durg (OpenStreetMap)",
                    "lat": float(hlat),
                    "lon": float(hlon),
                    "rating": None,
                    "phone": tags.get("phone") or "",
                }
            )
        if hospitals:
            return hospitals[:max_results]
    except MapsServiceError:
        pass
    # Fallback to verified local Bhilai/Durg hospitals in SQLite
    return [
        {
            "place_id": h["id"],
            "name": h["name"],
            "address": "Bhilai-Durg (Verified DB)",
            "lat": h["lat"],
            "lon": h["lon"],
            "rating": None,
            "phone": "",
        }
        for h in db_models.list_hospitals()[:max_results]
    ]


def compute_route(
    origin_lat: float, origin_lon: float, dest_lat: float, dest_lon: float
) -> dict[str, Any]:
    """Calculate road distance, ETA, and polyline via Google Routes API, or free OSRM if no key is set."""
    if not _has_google_key():
        url = (
            f"https://router.project-osrm.org/route/v1/driving/"
            f"{origin_lon},{origin_lat};{dest_lon},{dest_lat}"
            f"?overview=full&geometries=geojson"
        )
        data = _get_json(url)
        routes = data.get("routes") or []
        if data.get("code") != "Ok" or not routes:
            raise MapsServiceError("No drivable road route found via OSRM.", status_code=404)
        rt = routes[0]
        dist_m = int(round(float(rt.get("distance", 0))))
        dur_s = int(round(float(rt.get("duration", 0))))
        coords = [[float(c[1]), float(c[0])] for c in (rt.get("geometry") or {}).get("coordinates", [])]
        return {
            "distance_meters": dist_m,
            "distance_km": round(dist_m / 1000.0, 2),
            "duration_seconds": dur_s,
            "duration_min": max(1, (dur_s + 59) // 60) if dur_s else 0,
            "polyline": coords,
            "provider": "osrm-free",
        }
    url = "https://routes.googleapis.com/directions/v2:computeRoutes"
    payload = {
        "origin": {"location": {"latLng": {"latitude": origin_lat, "longitude": origin_lon}}},
        "destination": {"location": {"latLng": {"latitude": dest_lat, "longitude": dest_lon}}},
        "travelMode": "DRIVE",
        "routingPreference": "TRAFFIC_AWARE",
        "computeAlternativeRoutes": False,
    }
    mask = "routes.distanceMeters,routes.duration,routes.polyline.encodedPolyline"
    data = _post_json(url, payload, mask)
    routes = data.get("routes") or []
    if not routes:
        raise MapsServiceError("No drivable road route found between the coordinates.", status_code=404)
    route = routes[0]
    dist_m = int(route.get("distanceMeters", 0))
    dur_s = _parse_duration_seconds(route.get("duration"))
    encoded = (route.get("polyline") or {}).get("encodedPolyline", "")
    return {
        "distance_meters": dist_m,
        "distance_km": round(dist_m / 1000.0, 2),
        "duration_seconds": dur_s,
        "duration_min": max(1, (dur_s + 59) // 60) if dur_s else 0,
        "polyline": decode_polyline(encoded),
    }


def compute_route_matrix(
    origins: list[dict[str, float]], destinations: list[dict[str, float]]
) -> dict[tuple[int, int], dict[str, Any]]:
    """Calculate road distances and ETAs via Google Route Matrix API, or free OSRM Table API if no key is set."""
    if not origins or not destinations:
        return {}
    if not _has_google_key():
        pts = origins + destinations
        coords = ";".join(f"{p['lon']},{p['lat']}" for p in pts)
        src_idx = ";".join(str(i) for i in range(len(origins)))
        dst_idx = ";".join(str(len(origins) + j) for j in range(len(destinations)))
        url = (
            f"https://router.project-osrm.org/table/v1/driving/{coords}"
            f"?sources={src_idx}&destinations={dst_idx}&annotations=duration,distance"
        )
        data = _get_json(url)
        if data.get("code") != "Ok":
            raise MapsServiceError("OSRM route matrix failed.", status_code=502)
        durs = data.get("durations") or []
        dists = data.get("distances") or []
        matrix: dict[tuple[int, int], dict[str, Any]] = {}
        for i in range(len(origins)):
            for j in range(len(destinations)):
                dur = durs[i][j] if i < len(durs) and j < len(durs[i]) else None
                dist = dists[i][j] if i < len(dists) and j < len(dists[i]) else None
                if dur is None or dist is None:
                    continue
                dur_s = int(round(float(dur)))
                dist_m = int(round(float(dist)))
                matrix[(i, j)] = {
                    "distance_meters": dist_m,
                    "distance_km": round(dist_m / 1000.0, 2),
                    "duration_seconds": dur_s,
                    "duration_min": max(1, (dur_s + 59) // 60) if dur_s else 0,
                }
        return matrix
    url = "https://routes.googleapis.com/distanceMatrix/v2:computeRouteMatrix"
    payload = {
        "origins": [
            {"waypoint": {"location": {"latLng": {"latitude": o["lat"], "longitude": o["lon"]}}}}
            for o in origins
        ],
        "destinations": [
            {"waypoint": {"location": {"latLng": {"latitude": d["lat"], "longitude": d["lon"]}}}}
            for d in destinations
        ],
        "travelMode": "DRIVE",
        "routingPreference": "TRAFFIC_AWARE",
    }
    mask = "originIndex,destinationIndex,status,condition,distanceMeters,duration"
    elements = _post_json(url, payload, mask)
    if not isinstance(elements, list):
        raise MapsServiceError("Unexpected Route Matrix API response format.", status_code=502)

    matrix: dict[tuple[int, int], dict[str, Any]] = {}
    for el in elements:
        if el.get("condition") != "ROUTE_EXISTS":
            continue
        oi = int(el.get("originIndex", 0))
        di = int(el.get("destinationIndex", 0))
        dist_m = int(el.get("distanceMeters", 0))
        dur_s = _parse_duration_seconds(el.get("duration"))
        matrix[(oi, di)] = {
            "distance_meters": dist_m,
            "distance_km": round(dist_m / 1000.0, 2),
            "duration_seconds": dur_s,
            "duration_min": max(1, (dur_s + 59) // 60) if dur_s else 0,
        }
    return matrix


def compare_ambulance_hospital_options(
    accident_lat: float,
    accident_lon: float,
    ambulances: list[dict[str, Any]],
    hospitals: list[dict[str, Any]],
    top_n: int = 5,
) -> dict[str, Any]:
    """Compare ambulance-to-accident and accident-to-hospital road options via Route Matrix + Routes API."""
    if not ambulances:
        raise MapsServiceError("No available ambulances found in database.", status_code=404)
    if not hospitals:
        raise MapsServiceError("No nearby hospitals found.", status_code=404)

    acc_pt = [{"lat": accident_lat, "lon": accident_lon}]
    amb_matrix = compute_route_matrix(ambulances, acc_pt)
    hosp_matrix = compute_route_matrix(acc_pt, hospitals)

    ranked_ambulances: list[dict[str, Any]] = []
    for idx, amb in enumerate(ambulances):
        leg = amb_matrix.get((idx, 0))
        if leg:
            ranked_ambulances.append({**amb, **leg})
    ranked_ambulances.sort(key=lambda x: (x["duration_seconds"], x["distance_meters"]))

    ranked_hospitals: list[dict[str, Any]] = []
    for idx, hosp in enumerate(hospitals):
        leg = hosp_matrix.get((0, idx))
        if leg:
            ranked_hospitals.append({**hosp, **leg})
    ranked_hospitals.sort(key=lambda x: (x["duration_seconds"], x["distance_meters"]))

    if not ranked_ambulances or not ranked_hospitals:
        raise MapsServiceError(
            "Google Route Matrix API could not find drivable routes for the available options.",
            status_code=502,
        )

    combinations: list[dict[str, Any]] = []
    for amb in ranked_ambulances[:3]:
        for hosp in ranked_hospitals[:3]:
            total_s = amb["duration_seconds"] + hosp["duration_seconds"]
            total_m = amb["distance_meters"] + hosp["distance_meters"]
            combinations.append(
                {
                    "ambulance_id": amb["id"],
                    "ambulance_type": amb["type"],
                    "ambulance_eta_min": amb["duration_min"],
                    "ambulance_distance_km": amb["distance_km"],
                    "hospital_name": hosp["name"],
                    "hospital_place_id": hosp.get("place_id", ""),
                    "hospital_eta_min": hosp["duration_min"],
                    "hospital_distance_km": hosp["distance_km"],
                    "total_duration_seconds": total_s,
                    "total_eta_min": max(1, (total_s + 59) // 60),
                    "total_distance_km": round(total_m / 1000.0, 2),
                }
            )
    combinations.sort(key=lambda c: (c["total_duration_seconds"], c["total_distance_km"]))

    best_amb = ranked_ambulances[0]
    best_hosp = ranked_hospitals[0]
    route_to_scene = compute_route(best_amb["lat"], best_amb["lon"], accident_lat, accident_lon)
    route_to_hospital = compute_route(accident_lat, accident_lon, best_hosp["lat"], best_hosp["lon"])

    return {
        "ambulances": ranked_ambulances[:top_n],
        "hospitals": ranked_hospitals[:top_n],
        "combinations": combinations[:top_n],
        "recommended": {
            "ambulance": best_amb,
            "hospital": best_hosp,
            "route_to_scene": route_to_scene,
            "route_to_hospital": route_to_hospital,
        },
    }
