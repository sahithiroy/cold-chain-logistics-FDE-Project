"""
Phase 3 - Agent tools.

The three tools the dispatcher agent can call:
  - find_active_shipments: reads FDE_VIEWS.VW_ACTIVE_FLEET with the read-only
    agent login (USR_FDE_RO from Phase 2), never the admin login.
  - get_current_weather:   live weather from Open-Meteo (free, no API key).
  - search_sops:           searches the SOP chunks that Phase 1 put in Pinecone.

Every tool returns JSON text. When something fails (database down, no network)
the tool returns an "error" message instead of raising, so the agent can tell
the dispatcher what is unavailable and still use the other tools.

Usage (smoke-test each tool on its own, without the LLM):
    python src/agent_tools.py
"""

from __future__ import annotations

import json
import logging
import math
import os
from decimal import Decimal
from functools import cache
from pathlib import Path

import pyodbc
import requests
from dotenv import load_dotenv
from langchain_core.tools import tool
from langchain_huggingface import HuggingFaceEmbeddings
from langchain_pinecone import PineconeVectorStore

# __file__ is 'src/agent_tools.py'
PROJECT_ROOT = Path(__file__).resolve().parents[1]
load_dotenv(PROJECT_ROOT / ".env")

logger = logging.getLogger("agent_tools")

# Must match the model used in scripts/ingest_sop_pinecone.py, or search results are meaningless
EMBEDDING_MODEL = "sentence-transformers/all-MiniLM-L6-v2"
OPEN_METEO_URL = "https://api.open-meteo.com/v1/forecast"
EARTH_RADIUS_KM = 6371.0
KM_PER_DEGREE_LAT = 111.0

# Preferred first; the old built-in Windows "SQL Server" driver is a last resort
ODBC_DRIVERS = ("ODBC Driver 18 for SQL Server", "ODBC Driver 17 for SQL Server", "SQL Server")

# Open-Meteo weather codes (WMO), grouped into words a dispatcher understands
WEATHER_CODES = {
    0: "clear sky", 1: "mainly clear", 2: "partly cloudy", 3: "overcast",
    45: "fog", 48: "fog", 51: "light drizzle", 53: "drizzle", 55: "heavy drizzle",
    61: "light rain", 63: "rain", 65: "heavy rain", 71: "light snow", 73: "snow",
    75: "heavy snow", 80: "rain showers", 81: "rain showers", 82: "violent rain showers",
    95: "thunderstorm", 96: "thunderstorm with hail", 99: "thunderstorm with hail",
}


# ---------- Tool 1: fleet database ----------

def _connection_string() -> str:
    """Connection string for the agent's read-only login (never the admin login)."""
    user = os.getenv("AGENT_DB_USER")
    password = os.getenv("AGENT_DB_PASSWORD")
    if not user or not password:
        raise RuntimeError("AGENT_DB_USER / AGENT_DB_PASSWORD are missing in .env.")

    installed = pyodbc.drivers()
    driver = os.getenv("SQL_ODBC_DRIVER") or next((d for d in ODBC_DRIVERS if d in installed), None)
    if driver is None:
        raise RuntimeError("No SQL Server ODBC driver is installed. Install ODBC Driver 18 for SQL Server.")

    return (
        f"DRIVER={{{driver}}};"
        f"SERVER={os.getenv('SQL_SERVER_HOST', 'localhost')},{os.getenv('SQL_SERVER_PORT', '1433')};"
        "DATABASE=master;"
        f"UID={user};"
        f"PWD={password};"
        "Encrypt=no;"
        "TrustServerCertificate=yes;"
    )


def _distance_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Great-circle (haversine) distance between two points."""
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * EARTH_RADIUS_KM * math.asin(math.sqrt(a))


def _to_json_value(value):
    if isinstance(value, Decimal):
        return float(value)
    if hasattr(value, "isoformat"):
        return value.isoformat()
    return value


@tool(parse_docstring=True)
def find_active_shipments(latitude: float, longitude: float, radius_km: float = 50.0,
                          limit: int = 10) -> str:
    """Find active reefer shipments near a location, with their latest cargo temperature and risk.

    Use this when the dispatcher asks about trucks or shipments in a place.
    Each result has the cargo temperature in °C, risk classification, delay
    probability (0-1), cargo condition score (0 bad - 1 good) and the
    reading time in UTC. Results are sorted by distance, closest first.

    Args:
        latitude: Latitude of the place to search around, e.g. 33.8 for Los Angeles.
        longitude: Longitude of the place to search around, e.g. -118.1 for Los Angeles.
        radius_km: Search radius in kilometres (1-500).
        limit: Maximum number of shipments to return (1-50).
    """
    if not (-90 <= latitude <= 90 and -180 <= longitude <= 180):
        return json.dumps({"error": "Latitude must be -90..90 and longitude -180..180."})
    radius_km = min(max(radius_km, 1.0), 500.0)
    limit = min(max(int(limit), 1), 50)

    # A bounding box keeps the query small; the exact distance is checked below
    lat_delta = radius_km / KM_PER_DEGREE_LAT
    lon_delta = radius_km / (KM_PER_DEGREE_LAT * max(math.cos(math.radians(latitude)), 0.01))
    sql = (
        "SELECT shipment_id, reading_time_utc, latitude, longitude, cargo_temp_c, "
        "cargo_condition_score, risk_classification, delay_probability, route_risk_level "
        "FROM FDE_VIEWS.VW_ACTIVE_FLEET "
        "WHERE latitude BETWEEN ? AND ? AND longitude BETWEEN ? AND ?"
    )
    params = (latitude - lat_delta, latitude + lat_delta, longitude - lon_delta, longitude + lon_delta)

    try:
        with pyodbc.connect(_connection_string(), timeout=10, readonly=True) as conn:
            cursor = conn.cursor()
            cursor.execute(sql, params)
            columns = [c[0] for c in cursor.description]
            rows = [dict(zip(columns, map(_to_json_value, row))) for row in cursor.fetchall()]
    except (pyodbc.Error, RuntimeError) as exc:
        logger.warning("Fleet query failed: %s", exc)
        return json.dumps({"error": f"The fleet database is unavailable: {exc}"})

    for row in rows:
        row["distance_km"] = round(_distance_km(latitude, longitude, row["latitude"], row["longitude"]), 1)
    nearby = sorted((r for r in rows if r["distance_km"] <= radius_km), key=lambda r: r["distance_km"])

    return json.dumps({
        "search": {"latitude": latitude, "longitude": longitude, "radius_km": radius_km},
        "shipments_found": len(nearby),
        "shipments": nearby[:limit],
    })


# ---------- Tool 2: weather ----------

@tool(parse_docstring=True)
def get_current_weather(latitude: float, longitude: float) -> str:
    """Get the current weather and today's high temperature at a location.

    Use this when weather could affect cargo temperature or delays,
    e.g. a heatwave, storm or snow near a shipment.

    Args:
        latitude: Latitude of the location.
        longitude: Longitude of the location.
    """
    params = {
        "latitude": latitude,
        "longitude": longitude,
        "current": "temperature_2m,relative_humidity_2m,weather_code,wind_speed_10m",
        "daily": "temperature_2m_max,temperature_2m_min",
        "timezone": "auto",
        "forecast_days": 1,
    }
    try:
        response = requests.get(OPEN_METEO_URL, params=params, timeout=10)
        response.raise_for_status()
        data = response.json()
    except requests.RequestException as exc:
        logger.warning("Weather lookup failed: %s", exc)
        return json.dumps({"error": f"The weather service is unavailable: {exc}"})

    current, daily = data["current"], data["daily"]
    return json.dumps({
        "location": {"latitude": latitude, "longitude": longitude, "timezone": data.get("timezone")},
        "observed_at_local": current["time"],
        "air_temp_c": current["temperature_2m"],
        "today_high_c": daily["temperature_2m_max"][0],
        "today_low_c": daily["temperature_2m_min"][0],
        "humidity_pct": current["relative_humidity_2m"],
        "wind_kmh": current["wind_speed_10m"],
        "conditions": WEATHER_CODES.get(current["weather_code"], f"weather code {current['weather_code']}"),
    })


# ---------- Tool 3: SOP search ----------

@cache
def _sop_store() -> PineconeVectorStore:
    """Connect to the Pinecone SOP index once (loads the ~90 MB embedding model on first use)."""
    api_key = os.getenv("PINECONE_API_KEY")
    if not api_key:
        raise RuntimeError("PINECONE_API_KEY is missing in .env.")
    return PineconeVectorStore(
        index_name=os.getenv("PINECONE_INDEX_NAME", "cold-chain-sops"),
        embedding=HuggingFaceEmbeddings(model_name=EMBEDDING_MODEL),
        pinecone_api_key=api_key,
    )


@tool(parse_docstring=True)
def search_sops(query: str, k: int = 3) -> str:
    """Search the company safety rules (SOPs) for temperature limits, escalation tiers and required actions.

    Use this whenever the answer depends on company policy: allowed
    temperature ranges, what counts as a Tier 1 or Tier 2 incident, who to
    call and how fast, reefer failures, delays, weather events, vaccines.
    Quote the SOP ID (e.g. SOP-002) in your answer.

    Args:
        query: What to look up, e.g. "allowed temperature for fresh perishables".
        k: Number of SOP sections to return (1-6).
    """
    try:
        results = _sop_store().similarity_search_with_score(query, k=min(max(int(k), 1), 6))
    except Exception as exc:  # Pinecone / model download errors come in many types
        logger.warning("SOP search failed: %s", exc)
        return json.dumps({"error": f"The SOP search is unavailable: {exc}"})

    return json.dumps([
        {
            "sop_id": doc.metadata.get("sop_id"),
            "section": doc.metadata.get("section", ""),
            "relevance": round(score, 2),
            "text": doc.page_content,
        }
        for doc, score in results
    ])


TOOLS = [find_active_shipments, get_current_weather, search_sops]


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)s | %(message)s")
    for noisy in ("httpx", "sentence_transformers", "huggingface_hub", "urllib3"):
        logging.getLogger(noisy).setLevel(logging.WARNING)

    LA = {"latitude": 33.8, "longitude": -118.1}
    checks = [
        (find_active_shipments, {**LA, "radius_km": 50, "limit": 3}),
        (get_current_weather, LA),
        (search_sops, {"query": "allowed temperature for fresh perishables", "k": 2}),
    ]
    for fn, args in checks:
        print(f"\n=== {fn.name}({args})")
        print(fn.invoke(args)[:800])
