# Monitor multiparamétrico de tres señales

Monitor de signos vitales en tiempo real construido con Arduino UNO y Python, con
adquisición a 200 Hz, filtrado digital en streaming, detección de latidos,
alertas fisiológicas, detección de desconexión de sensores y almacenamiento en MySQL.

Proyecto final del Laboratorio de Electromedicina III (CBM412), Ingeniería Civil Biomédica,
Universidad de Valparaíso.

> **Señales monitoreadas:** temperatura corporal (NTC), pulso periférico (PPG) y ECG.
> Este proyecto **no incluye oximetría ni SpO₂**.

![Monitor en tiempo real](docs/01-monitor-tiempo-real.png)

*Las tres señales en adquisición simultánea. Los puntos rojos marcan los latidos
detectados; las tarjetas de la derecha muestran los parámetros derivados y el estado
de las alertas.*

---

## Tabla de contenidos

- [Qué resuelve](#qué-resuelve)
- [Arquitectura](#arquitectura)
- [Hardware](#hardware)
- [Protocolo serial](#protocolo-serial)
- [Decisiones de diseño](#decisiones-de-diseño)
- [Instalación](#instalación)
- [Uso](#uso)
- [Estructura del repositorio](#estructura-del-repositorio)
- [Limitaciones conocidas](#limitaciones-conocidas)

---

## Qué resuelve

Un monitor de paciente comercial integra adquisición analógica, acondicionamiento
digital, cálculo de parámetros derivados, alarmas y registro histórico. Este proyecto
reproduce esa cadena completa sobre hardware de bajo costo, con el objetivo de que
cada etapa quede explícita y sea verificable:

1. Adquisición analógica de tres señales fisiológicas de dinámicas muy distintas.
2. Acondicionamiento digital muestra por muestra, sin procesamiento por bloques.
3. Cálculo de frecuencia cardíaca por dos vías independientes (PPG y ECG).
4. Evaluación automática de la calidad de cada medición.
5. Alertas fisiológicas y detección de fallas de instrumentación.
6. Persistencia y consulta histórica.

---

## Arquitectura

```
┌─────────────────────┐        ┌──────────────────────────────────────────┐
│    Arduino UNO      │        │              Python (PyQt5)              │
│                     │        │                                          │
│  A0  NTC      5 Hz  │  USB   │  SerialWorker (QThread)                  │
│  A1  PPG    200 Hz  │ ─────> │        │                                 │
│  A2  ECG    200 Hz  │ 115200 │        ├─> StreamingECGFilter            │
│                     │  baud  │        ├─> StreamingBandpass (PPG)       │
│  CSV por línea      │        │        ├─> detección de picos y BPM      │
└─────────────────────┘        │        ├─> alertas fisiológicas          │
                               │        ├─> detección de desconexión      │
                               │        ├─> gráficos (pyqtgraph, 10 s)    │
                               │        └─> MySQL (1 fila / 10 s)         │
                               └──────────────────────────────────────────┘
```

La adquisición corre en un `QThread` separado de la interfaz. Esto no es un detalle
cosmético: si la lectura serial ocurriera en el hilo de la GUI, el repintado de los
gráficos introduciría pérdida de muestras y jitter en el tiempo de muestreo.

Tres ventanas independientes:

| Ventana | Clase | Función |
|---|---|---|
| Principal | `MonitorTresSenales` | Gráficos en tiempo real, tarjetas de valores, alertas |
| Búsqueda | `VentanaBusquedaRegistros` | Consulta de registros por rango de fecha y hora |
| Historial | `VentanaHistorialFC` | Gráfico histórico de frecuencia cardíaca |

---

## Hardware

| Pin | Señal | Sensor | Frecuencia |
|---|---|---|---|
| A0 | Temperatura | NTC 10 kΩ (β = 3950) | 5 Hz |
| A1 | Pulso / PPG | APDS-9008 | 200 Hz |
| A2 | ECG | Simulador analógico | 200 Hz |

**Divisor del NTC:** `5 V → NTC → A0 → R_fija 10 kΩ → GND`

La temperatura se calcula con la ecuación de Steinhart-Hart en su forma de
parámetro β único:

$$R_{NTC} = R_{fija} \cdot \left(\frac{1023}{ADC} - 1\right)$$

$$\frac{1}{T} = \frac{1}{T_0} + \frac{1}{\beta} \cdot \ln\!\left(\frac{R_{NTC}}{R_0}\right)$$

con $R_0 = 10\,k\Omega$ y $T_0 = 298{,}15\ K$ (25 °C).

---

## Protocolo serial

Una línea CSV por muestra, a 115200 baudios:

```
tiempo_ms,temperatura_c,ppg_raw,ecg_raw,ntc_adc
```

La quinta columna es deliberada: `ntc_adc` transporta el valor ADC **crudo** del NTC,
sin la saturación que aplica el cálculo de temperatura. Esto permite que Python
distinguya entre una temperatura fuera de rango y un cable desconectado, porque un
canal abierto se pega a uno de los rieles del ADC (cerca de 0 o de 1023) mientras que
el valor convertido ya vendría recortado y no delataría la falla.

---

## Decisiones de diseño

### Frecuencia de muestreo: 200 Hz

El filtro pasa-bajos del ECG está en 35 Hz, de modo que la banda útil retenida es
0,5–35 Hz. El criterio de Nyquist exige entonces

$$f_s \ge 2 \cdot f_{max} = 2 \cdot 35 = 70\ \mathrm{Hz}$$

Los 200 Hz dan un factor de sobremuestreo de aproximadamente 5,7× respecto de la
componente más alta conservada. Ese margen no es gratuito ni decorativo:

- La **detección de picos R** mejora con el sobremuestreo, porque la resolución
  temporal del instante del pico es $1/f_s = 5$ ms. A 70 Hz sería 14 ms, lo que
  introduce un error apreciable en los intervalos RR y por lo tanto en el BPM.
- Deja holgura antes del filtro antialiasing analógico, que en este montaje no existe
  como etapa dedicada.

El límite superior lo impone el hardware: `analogRead()` en el ATmega328P toma
aproximadamente 100 µs, y el ciclo lee tres canales, de modo que el presupuesto de
tiempo por iteración es del orden de 300–400 µs sobre los 5000 µs disponibles.

El enlace serial también tiene holgura. Cada línea ocupa unos 25 caracteres, lo que a
200 Hz da del orden de 5 kB/s, es decir unos 50 kbps con codificación 8N1. Sobre
115200 baudios eso corresponde a una ocupación aproximada del 43 % del enlace.
*(Estimación, no medición instrumentada.)*

### La temperatura se muestrea aparte, a 5 Hz

Un NTC en contacto con la piel tiene una constante térmica del orden de segundos.
Muestrearlo a 200 Hz no agrega información fisiológica: solo agrega ruido de
cuantización y consume ancho de banda del enlace serial. Por eso el firmware
recalcula la temperatura cada 200 ms y repite el último valor válido en las líneas
intermedias.

### Filtrado en streaming, no por bloques

Ambos filtros conservan su estado interno (`zi`) entre muestras consecutivas, usando
`scipy.signal.sosfilt` con condición inicial. Filtrar por bloques independientes
produciría un transitorio en cada frontera de bloque, que en pantalla aparece como
un escalón periódico y que puede ser confundido con un pico R por el detector.

El estado inicial se escala con la primera muestra (`zi_base * x[0]`) en lugar de
partir de cero, para evitar el transitorio de arranque del filtro.

### Cadena de acondicionamiento del ECG

| Etapa | Implementación | Qué elimina | Qué conserva |
|---|---|---|---|
| Mediana 5 muestras | buffer circular | artefactos impulsivos | morfología del QRS |
| Pasa-altos 0,5 Hz | Butterworth orden 2 | deriva de línea base, offset DC | onda P, QRS, onda T |
| Pasa-bajos 35 Hz | Butterworth orden 4 | ruido EMG de alta frecuencia | banda de monitoreo |
| Notch 50 Hz, Q = 30 | IIR convertido a SOS | interferencia de red eléctrica | el resto del espectro |

El notch está en **50 Hz** porque la red eléctrica chilena opera a esa frecuencia.
En un país con red de 60 Hz, `ECG_NOTCH_HZ` debe cambiarse.

El filtro de mediana va **primero y antes del IIR**, porque un artefacto impulsivo que
entra a un filtro recursivo se propaga durante varias muestras a través del estado
interno. Eliminarlo antes es más efectivo que intentar filtrarlo después.

Para la detección de QRS se usa una **banda separada de 5–18 Hz**, distinta de la
banda de visualización. Esa es la región donde el complejo QRS concentra su energía,
mientras que la onda T queda fuertemente atenuada. Esto evita que el detector cuente
ondas T como latidos, que es el modo de falla clásico de un detector de picos simple
aplicado sobre la señal completa.

### Detección de latidos y evaluación de calidad

El detector aplica umbral adaptativo (factor 0,70 sobre el máximo de la ventana),
suavizado de 40 ms y un período refractario de 300 ms, que corresponde al límite
fisiológico de ~200 lpm.

Los intervalos entre picos se validan contra la ventana 0,33–1,50 s, equivalente a
40–180 lpm. El BPM resultante se acepta solo si cae en 40–150 lpm; fuera de eso el
sistema reporta `sin_senal` en vez de entregar un número inventado.

La calidad se decide por el **coeficiente de variación** de los intervalos:

$$CV = \frac{\sigma_{IBI}}{\mu_{IBI}}$$

- $CV \le 0{,}15$ → `valida`
- $CV > 0{,}15$ → `irregular`

Esto distingue entre una señal limpia y una contaminada o con detección errática, sin
necesidad de inspección visual.

### Detección de desconexión de sensores

Un canal analógico desconectado no entrega cero: queda flotando y se pega a un riel
del ADC, o entrega un valor plano. El monitor declara desconexión cuando, en una
ventana de 1 s con mínimo 80 muestras, se cumple alguna de estas dos condiciones:

- más del 85 % de las muestras está en un riel (ADC ≤ 4 o ADC ≥ 1019), o
- el rango pico a pico de la ventana es menor que 3 cuentas de ADC (señal plana).

Esto separa una falla de instrumentación de un hallazgo clínico, que es una distinción
que un monitor real debe hacer para no disparar alarmas falsas.

### Base de datos: una fila cada 10 segundos

El sistema **no** guarda las 200 muestras por segundo. Guarda una fila por bloque de
10 s con los parámetros derivados: temperatura, BPM por PPG, BPM por ECG y la calidad
de cada uno.

La razón es que el valor clínico está en la tendencia de los parámetros, no en la forma
de onda cruda. Almacenar la señal completa generaría del orden de 2000 filas por
segundo sin aportar información para el historial, y dejaría la base inutilizable en
minutos.

Ambas consultas filtran por `fecha_hora BETWEEN ... AND ...` y ordenan por
`fecha_hora, id`, por lo que el esquema incluye un índice sobre `fecha_hora`.

### Dos estimaciones independientes de frecuencia cardíaca

El monitor calcula BPM por PPG y por ECG en paralelo, y no promedia los resultados.
Mantenerlos separados permite detectar discrepancias, que es justamente la
información diagnóstica: si el ECG da un BPM coherente y el PPG no, el problema está
en la perfusión periférica o en el acoplamiento del sensor óptico, no en el ritmo.

---

## Instalación

```bash
git clone https://github.com/max1jrdn/monitor-multiparametro.git
cd monitor-multiparametro
```

### 1. Firmware

Abrir `firmware/detectar.ino` en el Arduino IDE y cargarlo en un Arduino UNO.

### 2. Dependencias de Python

```bash
python -m venv env
source env/bin/activate        # Windows: env\Scripts\activate
pip install -r requirements.txt
```

### 3. Base de datos

Con MySQL corriendo (por ejemplo desde XAMPP):

```bash
mysql -u root -p < sql/schema.sql
```

### 4. Configuración local

```bash
cp config.example.py config.py
```

Editar `config.py` con las credenciales de la instalación local. El archivo
`config.py` está en `.gitignore` y no debe subirse al repositorio.

---

## Uso

```bash
python monitor.py
```

1. Pulsar **Actualizar** para listar los puertos serie disponibles.
2. Seleccionar el puerto del Arduino y pulsar **Conectar**.
3. Los gráficos muestran una ventana móvil de 10 s; los parámetros derivados y el
   registro en base de datos se actualizan cada 10 s.
4. **Buscar registros** e **Historial FC** abren las ventanas de consulta.

Si MySQL no está disponible, la interfaz sigue funcionando en modo visualización y
avisa que no podrá guardar registros.

---

## Estructura del repositorio

```
monitor-multiparametro/
├── firmware/
│   └── detectar.ino          Adquisición en Arduino UNO
├── sql/
│   └── schema.sql            Esquema de la base de datos
├── docs/                     Capturas e informe técnico (PDF y fuente LaTeX)
├── monitor.py                Aplicación PyQt5
├── config.example.py         Plantilla de configuración
├── requirements.txt
└── README.md
```

---

## Capturas

| | |
|---|---|
| ![Sin conexión](docs/02-monitor-sin-conexion.png) | ![Búsqueda](docs/03-busqueda-registros.png) |
| **Estado desconectado.** La interfaz distingue el estado de MySQL del estado del puerto serial, y muestra `sin_senal` en vez de valores inventados. | **Búsqueda por rango de fecha y hora.** Consulta directa a MySQL sobre `fecha_hora BETWEEN`. |
| ![Historial FC](docs/04-historial-frecuencia-cardiaca.png) | ![Estructura de la tabla](docs/05-estructura-tabla-mysql.png) |
| **Historial de frecuencia cardíaca.** Las dos estimaciones se grafican por separado: la traza del ECG es visiblemente más estable que la del PPG. | **Estructura de la tabla `registros`** en phpMyAdmin. |

---

## Limitaciones conocidas

Estas limitaciones son explícitas porque definen el alcance real del proyecto:

- **El ECG proviene de un simulador analógico**, no de electrodos sobre un paciente.
  No hay circuito de aislación ni protección de entrada, de modo que el montaje
  **no cumple IEC 60601-1** y no puede conectarse a una persona.
- Durante las pruebas se observó **acoplamiento entre el canal de PPG y el de ECG**.
  El filtrado reduce el efecto pero no elimina la causa, que es de montaje: ambos
  canales comparten la referencia de tierra del Arduino y los cables corren juntos.
- El notch está fijo en 50 Hz (red chilena).
- La tabla `registros` no tiene identificador de paciente: el sistema asume un único
  paciente monitoreado por sesión.
- La temperatura por NTC sobre la piel mide temperatura superficial, que es
  sistemáticamente menor que la temperatura central. Los umbrales de alerta
  (36,1–37,2 °C) están tomados de rangos de temperatura corporal de adulto en reposo
  y no fueron calibrados contra un termómetro clínico de referencia.

---

## Stack

`Arduino UNO` · `Python 3.11` · `PyQt5` · `pyqtgraph` · `NumPy` · `SciPy` ·
`pyserial` · `MySQL`
