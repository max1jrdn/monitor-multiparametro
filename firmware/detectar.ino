/*
  CBM412 — Arduino UNO: Temperatura (A0), Pulso (A1), ECG (A2)
  Protocolo serial a 115200 baudios:
  tiempo_ms,temperatura_c,ppg_raw,ecg_raw,ntc_adc

  La quinta columna (ntc_adc) permite detectar desconexión del NTC en A0.
*/

const byte PIN_NTC   = A0;
const byte PIN_PULSO = A1;   // APDS-9008
const byte PIN_ECG   = A2;   // Salida analógica del simulador ECG

// NTC: 5 V -> NTC -> A0 -> R fija 10 kΩ -> GND
const float R_FIJA = 10000.0;
const float R0 = 10000.0;
const float T0 = 298.15;      // 25 °C en Kelvin
const float BETA = 3950.0;

const unsigned long PERIODO_MUESTREO_US = 5000UL;  // 200 Hz
const unsigned long PERIODO_TEMP_US = 200000UL;    // 5 Hz

unsigned long proximoMuestreoUs = 0;
unsigned long ultimoTempUs = 0;
float temperaturaActualC = 0.0;

float temperaturaDesdeADC(int adc) {
  // Evita división por cero. El valor RAW se envía intacto a Python,
  // por lo que el programa puede detectar un cable desconectado.
  int adcSeguro = adc;
  if (adcSeguro <= 0) adcSeguro = 1;
  if (adcSeguro >= 1023) adcSeguro = 1022;

  // Conexión opción A:
  // 5V -> NTC -> A0 -> R fija -> GND
  float rNtc = R_FIJA * ((1023.0 / adcSeguro) - 1.0);
  float temperaturaK = 1.0 / ((1.0 / T0) + (1.0 / BETA) * log(rNtc / R0));

  return temperaturaK - 273.15;
}

void setup() {
  Serial.begin(115200);
  analogReference(DEFAULT);

  int ntcInicial = analogRead(PIN_NTC);
  temperaturaActualC = temperaturaDesdeADC(ntcInicial);

  unsigned long ahora = micros();
  proximoMuestreoUs = ahora;
  ultimoTempUs = ahora;
}

void loop() {
  unsigned long ahora = micros();

  if ((long)(ahora - proximoMuestreoUs) < 0) {
    return;
  }

  proximoMuestreoUs += PERIODO_MUESTREO_US;
  if (ahora - proximoMuestreoUs > PERIODO_MUESTREO_US) {
    proximoMuestreoUs = ahora + PERIODO_MUESTREO_US;
  }

  int ntcRaw = analogRead(PIN_NTC);
  if (ahora - ultimoTempUs >= PERIODO_TEMP_US) {
    ultimoTempUs = ahora;
    temperaturaActualC = temperaturaDesdeADC(ntcRaw);
  }

  int ppgRaw = analogRead(PIN_PULSO);
  int ecgRaw = analogRead(PIN_ECG);

  // tiempo_ms,temperatura_c,ppg_raw,ecg_raw,ntc_adc
  Serial.print(millis());
  Serial.print(',');
  Serial.print(temperaturaActualC, 2);
  Serial.print(',');
  Serial.print(ppgRaw);
  Serial.print(',');
  Serial.print(ecgRaw);
  Serial.print(',');
  Serial.println(ntcRaw);
}
