/*
 * thermatank_sender.ino — four-channel acquisition and transmission.
 *
 * Four INMP441 microphones on two I2S buses, sampled at a fixed rate and sent
 * to the laptop in binary blocks. Matches serial_link.py and data_logger.py.
 *
 * The piezo channel was removed after the pilot: its leak/baseline spectrum
 * ratio sat at about 0.9 flat across the band — marginally LESS energy during
 * a leak — and its readings swung the full 0-4095 ADC range. That is a sensor
 * reading interference, not vibration, because it had no op-amp front end.
 * Note for the record: the finding is "the piezo channel had no front-end
 * amplifier and so contributed nothing", not "vibration sensing does not work
 * for this problem". The data does not support the second claim.
 *
 * WIRING (as built)
 * -----------------
 *   bus A  I2S_NUM_0   SCK 33   WS 25   SD 32
 *            mic1  L/R -> GND
 *            mic2  L/R -> 3V3
 *   bus B  I2S_NUM_1   SCK 18   WS 19   SD 23
 *            mic3  L/R -> GND
 *            mic4  L/R -> 3V3
 *
 * CHANNEL ORDER ON THE WIRE
 * -------------------------
 *   mic1, mic2, mic3, mic4
 * Run data_logger.py with --channels mic1,mic2,mic3,mic4
 *
 * On this rig a mic with L/R tied to GND appears in the RIGHT I2S slot, not
 * the left — an ESP32 quirk, not a wiring fault — so the unpacking below
 * takes mic1 and mic3 from the right slot. Tap each mic and confirm once
 * after any rewiring.
 *
 * SAMPLE FORMAT
 * -------------
 * Everything is sent as uint16. The mics produce signed 24-bit values
 * left-aligned in a 32-bit word, so each is shifted down and offset to make
 * it unipolar:
 *
 *     wire_value = clamp((raw >> MIC_SHIFT) + 32768, 0, 65535)
 *
 * WRITE MIC_SHIFT DOWN. It is the `scale` constant in features.py, and
 * recordings made with different values are not comparable. MIC_SHIFT = 14
 * suits the levels measured on this rig: a loud leak reached about +/-7000
 * counts around the 32768 midpoint, so there is roughly 4x headroom before
 * clipping.
 *
 * RATE AND BANDWIDTH
 * ------------------
 *   4 ch x 8 kHz x 2 bytes = 64 kB/s, about 0.64 Mbit/s on the wire.
 *   At 921600 baud the link carries ~92 kB/s, so this runs at about 69% of
 *   capacity — comfortable. (With the piezo it was 87%, which is why short
 *   rate checks were jumpy.)
 *
 *   Do not raise SAMPLE_RATE_HZ to 16000 over USB serial: 4 channels would
 *   need 128 kB/s and the board's CP210x chip will not go fast enough. It
 *   silently falls back to a lower rate rather than reporting an error.
 *   16 kHz would need WiFi/TCP or an SD card. The pilot says it is not
 *   needed: the leak/baseline ratio peaks at 1.1-1.5 kHz and rolls off well
 *   before 4 kHz.
 *
 * KNOWN LIMITATION, worth recording in the report
 * -----------------------------------------------
 * The two I2S peripherals start independently, so mic1-mic2 are sample
 * aligned with each other and mic3-mic4 with each other, but there is a small
 * constant offset BETWEEN the two pairs. It does not affect leak detection.
 * It would affect time-difference localisation across pairs. It is constant
 * for a given power-up, so it can be calibrated out: record a sharp clap and
 * cross-correlate a bus-A channel against a bus-B channel; the lag is the
 * offset.
 *
 * BEFORE COLLECTING, always:
 *     python data_logger.py --port COM5 --baud 921600 --sample-rate 8000 \
 *         --channels mic1,mic2,mic3,mic4 --check-rate --duration 60
 * Use 60 s, not 10 — short measurements vary by several percent.
 */

#include <Arduino.h>
#include <driver/i2s.h>

// ---------------------------------------------------------------------------
// Configuration
// ---------------------------------------------------------------------------

static const uint32_t SAMPLE_RATE_HZ = 8000;
static const uint32_t SERIAL_BAUD    = 921600;

static const uint16_t BLOCK_SAMPLES  = 256;   // frames per transmitted block
static const uint16_t N_CHANNELS     = 4;     // mic1..mic4
static const int      MIC_SHIFT      = 14;    // raw 32-bit -> 16-bit. RECORD THIS.

static const uint16_t MAGIC = 0x55AA;

struct Bus { i2s_port_t port; int sck, ws, sd; };
static Bus busA = { I2S_NUM_0, 33, 25, 32 };   // mic1 (GND) + mic2 (3V3)
static Bus busB = { I2S_NUM_1, 18, 19, 23 };   // mic3 (GND) + mic4 (3V3)

// ---------------------------------------------------------------------------
// I2S
// ---------------------------------------------------------------------------

bool startBus(const Bus &b) {
  i2s_config_t cfg = {
    .mode = (i2s_mode_t)(I2S_MODE_MASTER | I2S_MODE_RX),
    .sample_rate = SAMPLE_RATE_HZ,
    .bits_per_sample = I2S_BITS_PER_SAMPLE_32BIT,
    .channel_format = I2S_CHANNEL_FMT_RIGHT_LEFT,
    .communication_format = I2S_COMM_FORMAT_STAND_I2S,
    .intr_alloc_flags = ESP_INTR_FLAG_LEVEL1,
    .dma_buf_count = 8,
    .dma_buf_len = 256,
    .use_apll = false
  };

  i2s_pin_config_t pins = {
    .mck_io_num   = I2S_PIN_NO_CHANGE,
    .bck_io_num   = b.sck,
    .ws_io_num    = b.ws,
    .data_out_num = I2S_PIN_NO_CHANGE,
    .data_in_num  = b.sd
  };

  if (i2s_driver_install(b.port, &cfg, 0, NULL) != ESP_OK) return false;
  if (i2s_set_pin(b.port, &pins) != ESP_OK) return false;
  i2s_set_clk(b.port, SAMPLE_RATE_HZ, I2S_BITS_PER_SAMPLE_32BIT,
              I2S_CHANNEL_STEREO);

  // The mics need time after power-up before their output is valid, and the
  // DMA buffers hold whatever was captured meanwhile. Settle, then discard.
  delay(200);
  i2s_zero_dma_buffer(b.port);

  static int32_t scratch[BLOCK_SAMPLES * 2];
  size_t br = 0;
  for (int i = 0; i < 4; i++) {
    i2s_read(b.port, scratch, sizeof(scratch), &br, pdMS_TO_TICKS(200));
  }
  return true;
}

// ---------------------------------------------------------------------------
// Buffers
// ---------------------------------------------------------------------------

static int32_t rawA[BLOCK_SAMPLES * 2];              // bus A: 2 slots per frame
static int32_t rawB[BLOCK_SAMPLES * 2];              // bus B
static uint16_t payload[BLOCK_SAMPLES * N_CHANNELS]; // interleaved output

static uint16_t seq = 0;
static uint32_t clipped = 0;

// Scale one raw I2S word into the unipolar 16-bit range used on the wire.
static inline uint16_t packMic(int32_t raw) {
  int32_t v = (raw >> MIC_SHIFT) + 32768;
  if (v < 0)      { v = 0;     clipped++; }
  if (v > 65535)  { v = 65535; clipped++; }
  return (uint16_t)v;
}

// ---------------------------------------------------------------------------

void setup() {
  Serial.begin(SERIAL_BAUD);
  delay(500);

  bool a = startBus(busA);
  bool b = startBus(busB);

  if (!a || !b) {
    // Never print text into the binary stream during normal operation; this
    // only runs when the device is unusable anyway.
    while (true) {
      Serial.printf("# I2S start failed: busA=%d busB=%d\n", (int)a, (int)b);
      delay(2000);
    }
  }
}

void loop() {
  size_t brA = 0, brB = 0;

  // Each read blocks until a full block of frames is available, so the I2S
  // peripherals set the pace for the whole loop.
  if (i2s_read(busA.port, rawA, sizeof(rawA), &brA,
               pdMS_TO_TICKS(500)) != ESP_OK) return;
  if (i2s_read(busB.port, rawB, sizeof(rawB), &brB,
               pdMS_TO_TICKS(500)) != ESP_OK) return;

  uint16_t framesA = brA / (2 * sizeof(int32_t));
  uint16_t framesB = brB / (2 * sizeof(int32_t));
  uint16_t frames  = framesA < framesB ? framesA : framesB;
  if (frames == 0) return;

  for (uint16_t i = 0; i < frames; i++) {
    // L/R tied to GND lands in the RIGHT slot on this rig, so mic1 and mic3
    // come from index 2i+1 and mic2 and mic4 from index 2i.
    uint16_t *out = &payload[i * N_CHANNELS];
    out[0] = packMic(rawA[2 * i + 1]);   // mic1, L/R = GND
    out[1] = packMic(rawA[2 * i    ]);   // mic2, L/R = 3V3
    out[2] = packMic(rawB[2 * i + 1]);   // mic3, L/R = GND
    out[3] = packMic(rawB[2 * i    ]);   // mic4, L/R = 3V3
  }

  uint16_t nValues = frames * N_CHANNELS;

  uint32_t sum = 0;
  for (uint16_t k = 0; k < nValues; k++) sum += payload[k];
  uint16_t checksum = (uint16_t)(sum % 65536UL);

  uint16_t header[4] = { MAGIC, seq, frames, N_CHANNELS };
  Serial.write((uint8_t *)header, sizeof(header));
  Serial.write((uint8_t *)payload, nValues * sizeof(uint16_t));
  Serial.write((uint8_t *)&checksum, sizeof(checksum));

  seq++;

  // `clipped` must never be printed into the binary stream. Inspect it with a
  // debugger, or temporarily comment out the Serial.write calls above, during
  // a dry run. It should be 0; a rising count means MIC_SHIFT is too small.
  (void)clipped;
}
