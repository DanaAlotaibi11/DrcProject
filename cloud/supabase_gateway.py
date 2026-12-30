"""Write EchoFlow model decisions to the existing Supabase table."""

import math
import os
from pathlib import Path


def connect():
    from dotenv import load_dotenv
    from supabase import create_client

    root = Path(__file__).resolve().parents[1]
    load_dotenv(root / ".env")
    url = os.getenv("SUPABASE_URL")
    key = os.getenv("SUPABASE_WRITE_KEY") or os.getenv("SUPABASE_KEY")
    if not url or not key:
        raise ValueError("Set SUPABASE_URL and SUPABASE_WRITE_KEY in the repository's local .env.")
    return create_client(url, key)


def upload_reading(client, *, device_id, status, readings=(None,) * 4, created_at=None):
    if status not in {"Waiting", "Normal", "Potential Leak"}:
        raise ValueError("Invalid detector status.")
    if not device_id.strip() or len(readings) != 4:
        raise ValueError("Provide a device ID and exactly four microphone values.")
    row = {"device_id": device_id, "status": status}
    for index, value in enumerate(readings, start=1):
        if value is not None and not math.isfinite(value):
            raise ValueError("Microphone values must be finite or null.")
        row[f"mic{index}"] = None if value is None else round(float(value), 2)
    if created_at is not None:
        row["created_at"] = created_at
    return client.table("sensor_readings").insert(row, returning="minimal").execute()
