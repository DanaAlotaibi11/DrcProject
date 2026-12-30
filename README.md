# EchoFlow

EchoFlow is a prototype for detecting potential water tank leaks using four INMP441 microphones, an ESP32, and a Python acoustic classifier. The current prototype uses audio only.

## Run the detector

From the repository root:

```sh
cd signal_processingV2
python -m pip install -r requirements.txt
python predict_leak.py --port COM4 --duration 10
```

Replace COM4 with the ESP32 port and close the Serial Monitor before running. The ESP32 must run the compatible binary-streaming sketch. The live display reports the mean of the latest five complete analysis windows once enough audio arrives. The final summary uses all complete windows in the session.

To analyze a recording you already have, run `python predict_leak.py --file path/to/recording.npz`. This mode reports individual windows and a session summary.

The bundled `model.npz` is preliminary. Live hardware behavior and detection performance on new sessions still need validation. Raw recordings are not published with this branch. To retrain, supply the locally collected dataset described in [the acquisition notes](signal_processingV2/README_NEW.md) and run `python train.py` from `signal_processingV2`.

## Operations dashboard

From the repository root, install `python -m pip install -r requirements.txt`.
Use the existing Supabase `sensor_readings` table. The detector writes
`device_id`, `status`, `created_at`, and `mic1` through `mic4`. The dashboard
also reads `id` for ordering. The microphone columns must accept nullable,
signed numeric values. The dashboard filters to `EchoFlow-01` by default so
older readings from the previous device are not mixed with percentage data.
The legacy vibration column is not read or written; this update does not drop
the column or delete any historical records.

1. On the ESP32-connected computer, set `SUPABASE_URL` and
   `SUPABASE_WRITE_KEY` in an untracked root `.env`. Use an authorized
   credential allowed to insert into `sensor_readings`; don't put the writer
   credential in Streamlit, in GitHub, or in chat.
2. With the equipment known to be operating normally, run
   `python signal_processingV2/predict_leak.py --port COM4 --duration 30 --measure-baseline`.
   Keep the four numbers printed after `--baseline-rms`. Recalibrate after
   changing microphone gain, positions, or acquisition settings.
3. Run the detector with
   `python signal_processingV2/predict_leak.py --port COM4 --duration 240 --publish --baseline-rms A B C D`
   and replace A–D with those numbers. Without a baseline, the model still
   publishes decisions, but microphone readings remain empty. Replace COM4 with
   the actual port. Do not run the serial monitor at the same time.
4. In the Streamlit app's secrets, set `SUPABASE_URL`, a
   `SUPABASE_KEY` with read access, and optionally `ECHOFLOW_DEVICE_ID` if
   the detector used `--device-id`. Start the dashboard with
   `streamlit run dashboard/app.py` locally, or select that entry point in the
   existing hosted app.

The detector publishes after the initial five analysis windows, using its
existing rolling model decision. The UI polls every three seconds. Microphone
values are changes from measured normal RMS, not leak probabilities or dB.
An old decision is not presented as current. The dashboard cannot produce live
alerts while the detector process or microphone stream is stopped.

### Optional: show the likely leak side

In the Streamlit secrets set `ECHOFLOW_MIC_SIDES` to four labels in the
physical order Mic 1, Mic 2, Mic 3, Mic 4. Allowed labels are `left`,
`right`, `front` and `rear`; repeated labels are allowed for microphones
covering the same side. Use the actual installation positions, with a fixed
front-facing orientation. With no mapping, the dashboard still shows the
general leak alert.

During a model leak alert, the dashboard estimates a side by comparing the
calibrated changes from normal, averaged within each side. It names a side
only when three consecutive alert readings agree and the same side is at
least 25 percentage points above both its normal level and the next side.
Missing or ambiguous readings leave the alert unspecific. This threshold is
a prototype heuristic: test it against controlled leaks at known sides and
ambient noise before using it operationally. A side is not a confirmed location.
