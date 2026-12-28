# EchoFlow

EchoFlow is a prototype for detecting potential water tank leaks using four INMP441 microphones, an ESP32, and a Python acoustic classifier. The current prototype uses audio only. Older documentation may refer to VibraTank, VibraFlow, or ThermaTank.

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
