/*
 * thermatank_sender.ino — five-channel acquisition and transmission.
 *
 * Four INMP441 microphones over two I2S buses, plus a piezo on ADC1, sampled
 * at 16 kHz and sent to the laptop in binary blocks. Matches serial_link.py
 * and data_logger.py exactly.
 *
 * WIRING (as built)
 * -----------------
 *   bus A  I2S_NUM_0   SCK 33   WS 25   SD 32
 *            mic1  L/R -> GND
 *            mic2  L/R -> 3V3
 *   bus B  I2S_NUM_1   SCK 18   WS 19   SD 23
 *            mic3  L/R -> GND
 *            mic4  L/R -> 3V3
 *   piezo              GPIO 34  (ADC1_CHANNEL_6, input-only, not a strapping pin)
 *
 * CHANNEL ORDER ON THE WIRE
 * -------------------------
 *   mic1, mic2, mic3, mic4, vibration
 * matching data_logger.py's default --channels. On this rig a mic with L/R
 * tied to GND appears in the RIGHT I2S slot, not the left — an ESP32 quirk,
 * not a wiring fault — so the unpacking below takes mic1 from the right slot
 * and mic2 from the left. Verify once by tapping each mic.
 *
 * SAMPLE FORMAT
 * -------------
 * Everything is sent as uint16. The mics produce signed 24-bit values
 * left-aligned in a 32-bit word, so each is shifted down by MIC_SHIFT and
 * offset by 32768 to make it unipolar:
 *
 *     wire_value = clamp((raw >> MIC_SHIFT) + 32768, 0, 65535)
 *
 * WRITE MIC_SHIFT DOWN. It is the `scale` constant in features.py — without
 * it the recorded numbers cannot be converted back to anything physical.
 * MIC_SHIFT = 14 suits the levels measured on this rig (raw peaks in the tens
 * of millions). Check it against a real drip before collecting: if CLIPPED
 * counts climb, increase it; if peaks sit near 32768 with barely any swing,
 * decrease it.
 *
 * The piezo is a 12-bit ADC reading, 0..4095, sent unchanged.
 *
 * TIMING
 * ------
 * The piezo is sampled by a hardware timer at exactly SAMPLE_RATE_HZ into a
 * ring buffer, NOT read in a burst while a block is assembled. Burst reads
 * would bunch the piezo samples in time, which distorts its spectrum — and
 * the spectrum is the whole point.
 *
 * KNOWN LIMITATION, worth recording in the report
 * -----------------------------------------------
 * The two I2S peripherals start independently, so mics 1-2 are sample-aligned
 * with each other and mics 3-4 with each other, but there is a small constant
 * offset BETWEEN the two pairs. It does not affect leak detection. It would
 * affect time-difference localisation across pairs. It is constant for a given
 * power-up, so it can be calibrated out: record a sharp clap, cross-correlate
 * a bus-A channel against a bus-B channel, and the lag is the offset.
 *
 * THROUGHPUT — TEST THIS BEFORE COLLECTING
 * ----------------------------------------
 *   16000 Hz x 5 ch x 2 bytes = 160 kB/s, about 1.6 Mbit/s on the wire.
 *   At 2000000 baud the link carries ~200 kB/s, so this runs at ~80% of
 *   capacity. That is workable but not generous.
 *
 *   The catch: this board's USB chip is a CP210x. The original CP2102 is
 *   specified to 1 Mbaud, which is NOT enough; the CP2102N goes to 3 Mbaud.
 *   So before collecting anything, run:
 *
 *       python data_logger.py --port COM3 --check-rate --duration 10
 *
 *   and confirm the achieved rate is ~16000 Hz. If it is far below, the USB
 *   bridge is the bottleneck, and the options are: record to an SD card and
 *   transfer afterwards, send over WiFi/TCP instead, or drop to fewer
 *   channels. Finding that out now costs ten seconds.
 */

#include <driver/i2s.h>
#include <driver/adc.h>

// ---------------------------------------------------------------------------
// Configuratio
// ---------------------------------------------------------------------------

static const uint32_t SAMPLE_RATE_HZ = 8000;
static const uint32_t SERIAL_BAUD    = 921600;

static const uint16_t BLOCK_SAMPLES  = 256;   // frames per transmitted block
static const uint16_t N_CHANNELS     = 5;     // mic1..mic4, vibration
static const int      MIC_SHIFT      = 14;    // raw 32-bit -> 16-bit. RECORD THIS.

static const adc1_channel_t PIEZO_CH = ADC1_CHANNEL_6;   // GPIO 34

static const uint16_t MAGIC = 0x55AA;

struct Bus { i2s_port_t port; int sck, ws, sd; };
static Bus busA = { I2S_NUM_0, 33, 25, 32 };   // mic1 (GND) + mic2 (3V3)
static Bus busB = { I2S_NUM_1, 18, 19, 23 };   // mic3 (GND) + mic4 (3V3)

// ---------------------------------------------------------------------------
// Piezo ring buffer, filled by the timer ISR
// ---------------------------------------------------------------------------

static const uint16_t PIEZO_RING = 2048;      // power of two
static volatile uint16_t piezoBuf[PIEZO_RING];
static volatile uint32_t piezoHead = 0;       // written by ISR
static volatile uint32_t piezoTail = 0;       // read by loop()
static volatile uint32_t piezoOverruns = 0;

static hw_timer_t *piezoTimer = nullptr;
static portMUX_TYPE piezoMux = portMUX_INITIALIZER_UNLOCKED;

void IRAM_ATTR onPiezoTimer() {
  portENTER_CRITICAL_ISR(&piezoMux);
  uint32_t head = piezoHead;
  uint32_t next = (head + 1) & (PIEZO_RING - 1);
  if (next == piezoTail) {
    // loop() has fallen behind. Drop the oldest sample rather than stall the
    // ISR, and count it so the loss is visible instead of silent.
    piezoTail = (piezoTail + 1) & (PIEZO_RING - 1);
    piezoOverruns++;
  }
  piezoBuf[head] = (uint16_t)adc1_get_raw(PIEZO_CH);
  piezoHead = next;
  portEXIT_CRITICAL_ISR(&piezoMux);
}

static inline uint16_t piezoAvailable() {
  portENTER_CRITICAL(&piezoMux);
  uint32_t h = piezoHead, t = piezoTail;
  portEXIT_CRITICAL(&piezoMux);
  return (uint16_t)((h - t) & (PIEZO_RING - 1));
}

static inline uint16_t piezoPop(uint16_t fallback) {
  uint16_t v = fallback;
  portENTER_CRITICAL(&piezoMux);
  if (piezoHead != piezoTail) {
    v = piezoBuf[piezoTail];
    piezoTail = (piezoTail + 1) & (PIEZO_RING - 1);
  }
  portEXIT_CRITICAL(&piezoMux);
  return v;
}

// ---------------------------------------------------------------------------
// I2S
// ---------------------------------------------------------------------------

bool startBus(const Bus &b, const char *name) {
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

  static int32_t scratch[256 * 2];
  size_t br = 0;
  for (int i = 0; i < 4; i++) {
    i2s_read(b.port, scratch, sizeof(scratch), &br, pdMS_TO_TICKS(200));
  }
  (void)name;
  return true;
}

// ---------------------------------------------------------------------------
// Buffers
// ---------------------------------------------------------------------------

static int32_t rawA[256 * 2];                      // bus A: 2 slots per frame
static int32_t rawB[256 * 2];                      // bus B
static uint16_t payload[256 * 5];                  // interleaved output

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

  adc1_config_width(ADC_WIDTH_BIT_12);
  adc1_config_channel_atten(PIEZO_CH, ADC_ATTEN_DB_11);   // ~0-3.3 V

  bool a = startBus(busA, "busA");
  bool b = startBus(busB, "busB");

  if (!a || !b) {
    // Never print text into the binary stream during normal operation; this
    // only runs when the device is unusable anyway.
    while (true) {
      Serial.printf("# I2S start failed: busA=%d busB=%d\n", (int)a, (int)b);
      delay(2000);
    }
  }

  // Timer 0, prescaler 80 -> 1 MHz tick, so the alarm value is microseconds.
  piezoTimer = timerBegin(SAMPLE_RATE_HZ*50);
  timerAttachInterrupt(piezoTimer, &onPiezoTimer);
  timerAlarm(piezoTimer,50,true,0);

  // Let the piezo ring fill a little so the first block is not short.
  delay(50);
}

void loop() {
  size_t brA = 0, brB = 0;

  // Each read blocks until a full block of frames is available, so the I2S
  // peripherals set the pace for the whole loop.
  if (i2s_read(busA.port, rawA, BLOCK_SAMPLES * 2 * sizeof(int32_t),
               &brA, pdMS_TO_TICKS(500)) != ESP_OK) return;
  if (i2s_read(busB.port, rawB, BLOCK_SAMPLES * 2 * sizeof(int32_t),
               &brB, pdMS_TO_TICKS(500)) != ESP_OK) return;

  uint16_t framesA = brA / (2 * sizeof(int32_t));
  uint16_t framesB = brB / (2 * sizeof(int32_t));
  uint16_t frames  = framesA < framesB ? framesA : framesB;
  if (frames == 0) return;

  uint16_t lastPiezo = 2048;   // mid-scale, used only if the ring runs dry

  for (uint16_t i = 0; i < frames; i++) {
    // L/R tied to GND lands in the RIGHT slot on this rig, so mic1 and mic3
    // come from index 2i+1 and mic2 and mic4 from index 2i.
    uint16_t *out = &payload[i * N_CHANNELS];
    out[0] = packMic(rawA[2 * i + 1]);   // mic1, L/R = GND
    out[1] = packMic(rawA[2 * i    ]);   // mic2, L/R = 3V3
    out[2] = packMic(rawB[2 * i + 1]);   // mic3, L/R = GND
    out[3] = packMic(rawB[2 * i    ]);   // mic4, L/R = 3V3
    lastPiezo = piezoPop(lastPiezo);
    out[4] = lastPiezo;                  // vibration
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

  // `clipped` and `piezoOverruns` must never be printed into the binary
  // stream. Inspect them with a debugger, or temporarily comment out the
  // Serial.write calls above and print them instead, during a dry run.
  // Both should be 0. A rising `clipped` means MIC_SHIFT is too small;
  // a rising `piezoOverruns` means the loop cannot keep up.
  (void)clipped;
  (void)piezoOverruns;
}
