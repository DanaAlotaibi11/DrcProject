"""Explicit connection smoke test; writes a Waiting row, not a leak alert."""

from supabase_gateway import connect, upload_reading

if __name__ == "__main__":
    upload_reading(connect(), device_id="EchoFlow-01", status="Waiting")
    print("Waiting row sent.")
