"""Inspect the latest published EchoFlow row from the repository root."""

from supabase_gateway import connect

if __name__ == "__main__":
    result = (connect().table("sensor_readings")
              .select("device_id,status,created_at,mic1,mic2,mic3,mic4")
              .eq("device_id", "EchoFlow-01")
              .order("created_at", desc=True).limit(1).execute())
    print(result.data[0] if result.data else "No EchoFlow readings found.")
