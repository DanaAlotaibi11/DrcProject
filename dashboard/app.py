"""EchoFlow operator display. Reads live model output from Supabase."""

import html
from datetime import timedelta

import pandas as pd
import numpy as np
import plotly.graph_objects as go
import streamlit as st
from supabase import create_client

MICS = ["mic1", "mic2", "mic3", "mic4"]
LEAK = "Potential Leak"
GREEN, RED = "#006f68", "#a83748"
MAX_GAP = pd.Timedelta(seconds=5)
STALE = pd.Timedelta(seconds=15)
ZONE = "Asia/Riyadh"
SIDES = {"left", "right", "front", "rear"}
SIDE_WINDOWS = 3
SIDE_MARGIN = 25.0  # Prototype heuristic; percentage points, not confidence.

st.set_page_config(page_title="EchoFlow", layout="wide")
st.markdown("""
<style>
.stApp {background:#f1f6f5;color:#173139}
[data-testid="stHeader"] {background:#fff}
.block-container {max-width:1280px;padding:2.5rem 2rem}
.echo-brand {display:flex;align-items:center;gap:20px;border-bottom:1px solid #dce7e5;padding-bottom:20px;margin-bottom:22px}
.echo-brand strong {font-size:30px;letter-spacing:-.7px}
.echo-brand span {font-size:15px;border-left:1px solid #cbdcda;padding-left:20px;color:#365257}
.echo-alert {--tint:#e7f4ef;--ink:#125b51;display:grid;grid-template-columns:63% 37%;background:#fff;border:1px solid #dce7e5;border-radius:14px;overflow:hidden;margin-bottom:18px}
.echo-alert.leak {--tint:#fdebed;--ink:#7d2030;border-color:#ead4d8}
.echo-alert.waiting {--tint:#eef2f4;--ink:#314c59}
.echo-state {background:var(--tint);clip-path:polygon(0 0,100% 0,93% 100%,0 100%);padding:16px 36px 16px 23px;color:var(--ink)}
.echo-state small {background:white;border-radius:20px;padding:4px 10px;font-weight:700}
.echo-state h1 {font-size:30px;line-height:1.15;color:var(--ink);margin:7px 0 2px;padding:0;letter-spacing:-.6px}
.echo-state p {font-size:15px;margin:0;color:var(--ink)}
.echo-times {display:grid;grid-template-columns:1fr 1fr;gap:14px;padding:20px 22px 16px 8px}
.echo-time b,.echo-time strong {display:block}
.echo-time b {font-size:14px;margin-bottom:6px}
.echo-time strong {font:700 19px ui-monospace,monospace;margin-top:6px}
.echo-time i {display:block;border-top:2px solid var(--tint);position:relative}
.echo-time i:before {content:"";position:absolute;height:8px;width:8px;border:2px solid var(--ink);background:#fff;border-radius:50%;top:-5px;left:0}
.echo-section {display:flex;justify-content:space-between;align-items:center;gap:12px}
.echo-section h2 {font-size:23px;padding:0;margin:0;color:#173139}
.echo-section span {font-size:13px;font-weight:600;color:#365257}
.echo-section .echo-pill {background:#e1eeeb;border-radius:30px;padding:5px 11px}
.echo-mics {display:grid;grid-template-columns:repeat(4,minmax(0,1fr));padding:16px 0;border:1px solid #dce7e5;border-radius:13px;background:#fff}
.echo-mic {min-width:0;border-right:1px solid #dce7e5;padding:2px 16px}
.echo-mic:last-child {border-right:0}
.echo-mic b {font-size:15px}
.echo-mic div {display:flex;justify-content:space-between;align-items:end;gap:8px;margin-top:15px}
.echo-mic strong {font-size:clamp(19px,2.5vw,31px);letter-spacing:-.7px;white-space:nowrap}
.echo-mic svg {width:43%;max-width:110px;height:auto}
@media(max-width:650px) {
 .block-container {padding:2rem 1rem}.echo-alert {grid-template-columns:1fr}.echo-state {clip-path:none}.echo-times {padding:14px 18px}
 .echo-mics {grid-template-columns:repeat(2,minmax(0,1fr));row-gap:18px}.echo-mic:nth-child(even) {border-right:0}
 .echo-brand {gap:12px}.echo-brand span {padding-left:12px}.echo-section h2 {font-size:19px}
}
</style>
""", unsafe_allow_html=True)
st.markdown('<header class="echo-brand"><strong>EchoFlow</strong><span>Operations monitor</span></header>',
            unsafe_allow_html=True)


@st.cache_resource
def client():
    return create_client(st.secrets["SUPABASE_URL"], st.secrets["SUPABASE_KEY"])


def load(now):
    device = st.secrets.get("ECHOFLOW_DEVICE_ID", "EchoFlow-01")
    rows = (client().table("sensor_readings").select("id,created_at,status," + ",".join(MICS))
            .eq("device_id", device).gte("created_at", (now - timedelta(minutes=4)).isoformat())
            .lte("created_at", now.isoformat()).order("created_at", desc=True).limit(500).execute().data)
    df = pd.DataFrame(rows or [], columns=["id", "created_at", "status", *MICS])
    df["created_at"] = pd.to_datetime(df["created_at"], utc=True, errors="coerce")
    for name in MICS:
        df[name] = pd.to_numeric(df[name], errors="coerce")
    return df.dropna(subset=["created_at"]).sort_values(["created_at", "id"]).reset_index(drop=True)


def local_time(t):
    return "—" if t is None else t.tz_convert(ZONE).strftime("%H:%M:%S")


def groups(df):
    t = df["created_at"]
    return ((df.status != df.status.shift()) | (t.diff() > MAX_GAP)).cumsum()


def likely_side(df, placement):
    """Return a configured side only when consecutive leak windows agree."""
    if not isinstance(placement, (list, tuple)) or len(placement) != len(MICS):
        return None
    if any(not isinstance(side, str) or side not in SIDES for side in placement):
        return None
    directions = sorted(set(placement))
    recent = df.tail(SIDE_WINDOWS)
    if (len(directions) < 2 or len(recent) < SIDE_WINDOWS
            or not recent.status.eq(LEAK).all()
            or recent.created_at.duplicated().any()
            or recent.created_at.diff().gt(pd.Timedelta(seconds=2.5)).any()
            or not np.isfinite(recent[MICS].to_numpy(dtype=float)).all()):
        return None
    channels = {side: [mic for mic, mapped in zip(MICS, placement) if mapped == side]
                for side in directions}
    scores = pd.DataFrame({side: recent[mics].mean(axis=1) for side, mics in channels.items()})
    winners = set()
    for values in scores.to_dict("records"):
        ranking = sorted(values, key=values.get, reverse=True)
        top, runner_up = ranking[:2]
        if values[top] - max(0.0, values[runner_up]) < SIDE_MARGIN:
            return None
        winners.add(top)
    return next(iter(winners)) if len(winners) == 1 else None


def status_banner(df, now):
    t = None if df.empty else df.created_at.iloc[-1]
    fresh = t is not None and now - t <= STALE
    status = df.status.iloc[-1] if fresh else "Waiting"
    start = None
    if status == LEAK:
        kind, badge, title, detail = "leak", "Active alert", "Possible leak", "Inspect the area to confirm."
        side = likely_side(df, st.secrets.get("ECHOFLOW_MIC_SIDES"))
        if side is not None:
            title = f"Possible leak on the {side} side"
        grp = groups(df)
        start = df.loc[grp == grp.iloc[-1], "created_at"].iloc[0]
        if start == df.created_at.iloc[0]:
            start = None  # the alert may pre-date the displayed history
    elif status == "Normal":
        kind, badge, title, detail = "normal", "Monitoring", "Normal operation", "No active leak alert."
    else:
        kind, badge, title, detail = "waiting", "Connection status", "No recent decision", "Waiting for model output."
    start_label = "Before view" if start is None and status == LEAK else local_time(start)
    st.markdown(f"""
      <section class="echo-alert {kind}"><div class="echo-state"><small>{badge}</small>
      <h1>{title}</h1><p>{detail}</p></div><div class="echo-times">
      <div class="echo-time"><b>Alert started</b><i></i><strong>{start_label}</strong></div>
      <div class="echo-time"><b>Last reading</b><i></i><strong>{local_time(t)}</strong></div>
      </div></section>""", unsafe_allow_html=True)


def signal_chart(df, now):
    fig = go.Figure()
    shapes, annotations = [], []
    df = df.copy()
    df["change"] = df[MICS].mean(axis=1, skipna=False)
    previous = None
    for _, part in df.groupby(groups(df), sort=False):
        status = part.status.iloc[0]
        first, last = part.created_at.iloc[0], part.created_at.iloc[-1]
        if status == LEAK:
            x0 = first.tz_convert(ZONE).tz_localize(None).isoformat()
            x1 = (last + pd.Timedelta(seconds=1)).tz_convert(ZONE).tz_localize(None).isoformat()
            shapes.append(dict(type="rect", xref="x", yref="paper", x0=x0, x1=x1,
                               y0=0, y1=1, fillcolor="#fdebed", line=dict(width=0), layer="below"))
            shapes.append(dict(type="line", xref="x", yref="paper", x0=x0, x1=x0, y0=0, y1=1,
                               line=dict(color=RED, dash="dot", width=1)))
            if first != df.created_at.iloc[0]:
                annotations.append(dict(x=x0, y=0.96, xref="x", yref="paper", xanchor="right",
                                   text=f"{local_time(first)} · Alert starts", showarrow=False,
                                   bgcolor="#fff", bordercolor="#edc7cc", borderpad=4,
                                   font=dict(color="#7d2030", size=12)))
        points = part
        if previous is not None and first - previous.created_at.iloc[-1] <= MAX_GAP:
            points = pd.concat([previous.tail(1), part])
        if status in {"Normal", LEAK}:
            fig.add_trace(go.Scatter(x=points.created_at.dt.tz_convert(ZONE).dt.tz_localize(None),
                                     y=points.change, mode="lines+markers" if len(points) == 1 else "lines",
                                     line=dict(color=RED if status == LEAK else GREEN, width=3),
                                     name="Possible leak" if status == LEAK else "Sound level",
                                     hovertemplate="%{y:+.0f}% vs. normal<extra></extra>",
                                     showlegend=False, connectgaps=False))
        previous = part if status in {"Normal", LEAK} else None
    end = now.tz_convert(ZONE).tz_localize(None)
    shapes.append(dict(type="line", xref="paper", yref="y", x0=0, x1=1, y0=0, y1=0,
                       line=dict(color="#8ba3a2", dash="dash", width=1)))
    fig.update_layout(height=275, margin=dict(l=15, r=16, t=12, b=18),
                      shapes=shapes, annotations=annotations,
                      paper_bgcolor="#fff", plot_bgcolor="#fff",
                      font=dict(color="#173139", size=13),
                      xaxis=dict(range=[end - pd.Timedelta(minutes=4), end], tickformat="%H:%M", showgrid=False),
                      yaxis=dict(ticksuffix="%", gridcolor="#e2eae9", zeroline=False))
    st.plotly_chart(fig, use_container_width=True, config={"displayModeBar": False})
    st.caption("0% = normal level · Red shading = possible leak interval")


def spark(series, timestamps):
    rows = list(zip(series.tail(20), timestamps.tail(20)))
    valid = [v for v, _ in rows if pd.notna(v)]
    if len(valid) < 2:
        return ""
    lo, hi = min(valid), max(valid)
    points, paths, last = [], [], None
    for i, (value, current) in enumerate(rows):
        if pd.isna(value) or (last is not None and current - last > MAX_GAP):
            if len(points) > 1:
                paths.append(" ".join(points))
            points = []
        if pd.notna(value):
            points.append(f"{i * 96 / (len(rows)-1):.1f},{25 - 21 * (value-lo) / max(hi-lo, 1):.1f}")
        last = current
    if len(points) > 1:
        paths.append(" ".join(points))
    lines = "".join(f'<polyline points="{p}"/>' for p in paths)
    return f'<svg aria-hidden="true" viewBox="-1 0 98 28" fill="none" stroke="{GREEN}" stroke-width="2">{lines}</svg>'


@st.fragment(run_every=3)
def monitor():
    now = pd.Timestamp.now(tz="UTC")
    try:
        df = load(now)
    except Exception:
        st.error("Could not load Supabase readings. Check the Streamlit connection and read permissions.")
        return
    status_banner(df, now)
    with st.container(border=True):
        st.markdown('<div class="echo-section"><h2>Sound level over time</h2><span>Last 4 minutes · AST</span></div>',
                    unsafe_allow_html=True)
        if not df[MICS].notna().all(axis=1).any():
            st.info("No calibrated sound readings yet.")
        else:
            signal_chart(df, now)
    st.markdown('<div class="echo-section"><h2>Microphone readings</h2><span class="echo-pill">Change from normal</span></div>',
                unsafe_allow_html=True)
    fresh = not df.empty and now - df.created_at.iloc[-1] <= STALE
    cards = []
    for i, column in enumerate(MICS, 1):
        value = df[column].iloc[-1] if fresh else None
        label = f"{value:+.0f}%" if pd.notna(value) and round(value) != 0 else ("0%" if pd.notna(value) else "—")
        cards.append(f'<div class="echo-mic"><b>Mic {i}</b><div><strong>{html.escape(label)}</strong>'
                     f'{spark(df[column], df.created_at) if fresh else ""}</div></div>')
    st.markdown('<div class="echo-mics">' + "".join(cards) + '</div>', unsafe_allow_html=True)


monitor()
