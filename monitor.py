import sys
import time
from collections import deque
from datetime import datetime

import mysql.connector
from mysql.connector import Error

import numpy as np
import pyqtgraph as pg
import serial
import serial.tools.list_ports
from scipy.signal import butter, sosfilt, sosfilt_zi, iirnotch, tf2sos

from PyQt5.QtCore import QDateTime, QThread, QTimer, Qt, pyqtSignal
from PyQt5.QtWidgets import (
    QApplication,
    QAbstractItemView,
    QComboBox,
    QDateTimeEdit,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QHeaderView,
    QMainWindow,
    QMessageBox,
    QPushButton,
    QSizePolicy,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)


# ============================================================
# Configuración general
# ============================================================
BAUDRATE = 115200
FS = 200.0                    
VENTANA_GRAFICA_S = 10.0
BLOQUE_CALCULO_S = 10.0
TIMEOUT_SERIAL_S = 3.0


# ============================================================
# Configuración local (config.py, fuera del repositorio)
# ============================================================
# Las credenciales de MySQL y la frecuencia de la red eléctrica se leen
# desde config.py para no dejarlas escritas en el código fuente. Si el
# archivo no existe, se usan los valores de una instalación XAMPP local.
try:
    import config
except ImportError:
    config = None


def _conf(nombre, por_defecto):
    """Devuelve el valor de config.py si existe; si no, el valor por defecto."""
    if config is None:
        return por_defecto
    return getattr(config, nombre, por_defecto)


# ============================================================
# Alertas fisiológicas (adulto en reposo)
# ============================================================
TEMP_BAJA_C = 36.1
TEMP_ALTA_C = 37.2
FC_BAJA_BPM = 60
FC_ALTA_BPM = 100

# ============================================================
# Detección de desconexión de entradas analógicas
# ============================================================
ADC_RAIL_LOW = 4
ADC_RAIL_HIGH = 1019
DESCONEXION_VENTANA_S = 1.0
DESCONEXION_FRACCION_RAIL = 0.85
DESCONEXION_RANGO_PLANO = 3.0
DESCONEXION_MIN_MUESTRAS = 80
PPG_INVERTIR_PICOS = True
ECG_INVERTIR_PICOS = False

# --- Acondicionamiento digital específico para ECG ---
ECG_HP_HZ = 0.5
ECG_LP_HZ = 35.0
ECG_NOTCH_HZ = _conf("FRECUENCIA_RED_HZ", 50.0)   # Chile: 50 Hz
ECG_NOTCH_Q = 30.0
ECG_MEDIANA_MUESTRAS = 5  

ECG_QRS_LOW_HZ = 5.0
ECG_QRS_HIGH_HZ = 18.0
ECG_SUAVIZADO_S = 0.04
ECG_FACTOR_UMBRAL = 0.70
ECG_REFRACTARIO_S = 0.30

DB_HOST = _conf("DB_HOST", "127.0.0.1")
DB_PORT = _conf("DB_PORT", 3306)
DB_USER = _conf("DB_USER", "root")
DB_PASSWORD = _conf("DB_PASSWORD", "")
DB_NAME = _conf("DB_NAME", "electromedicina")


# ============================================================
# Base de datos MySQL
# ============================================================
class DatabaseManager:
    """Conexión e inserción de una fila por cada bloque de 10 segundos."""

    def __init__(self):
        self.conexion = None

    def conectar(self):
        self.cerrar()
        self.conexion = mysql.connector.connect(
            host=DB_HOST,
            port=DB_PORT,
            user=DB_USER,
            password=DB_PASSWORD,
            database=DB_NAME,
            autocommit=True,
        )

    def disponible(self):
        return self.conexion is not None and self.conexion.is_connected()

    def guardar_registro(
        self,
        fecha_hora,
        temperatura,
        bpm_pulso,
        bpm_ecg,
        calidad_pulso,
        calidad_ecg,
    ):
        if not self.disponible():
            raise Error("No hay conexión activa con MySQL.")

        consulta = """
            INSERT INTO registros (
                fecha_hora,
                temperatura,
                bpm_pulso,
                bpm_ecg,
                calidad_pulso,
                calidad_ecg
            )
            VALUES (%s, %s, %s, %s, %s, %s)
        """

        valores = (
            fecha_hora,
            float(temperatura),
            int(bpm_pulso),
            int(bpm_ecg),
            str(calidad_pulso),
            str(calidad_ecg),
        )

        cursor = self.conexion.cursor()
        try:
            cursor.execute(consulta, valores)
        finally:
            cursor.close()

    def buscar_registros(self, inicio, termino):
        """Consulta registros guardados dentro de un rango inclusivo de fecha/hora."""
        if not self.disponible():
            self.conectar()

        consulta = """
            SELECT
                id,
                fecha_hora,
                temperatura,
                bpm_pulso,
                bpm_ecg,
                calidad_pulso,
                calidad_ecg
            FROM registros
            WHERE fecha_hora BETWEEN %s AND %s
            ORDER BY fecha_hora ASC, id ASC
        """

        cursor = self.conexion.cursor(dictionary=True)
        try:
            cursor.execute(consulta, (inicio, termino))
            return cursor.fetchall()
        finally:
            cursor.close()

    def buscar_frecuencias(self, inicio, termino):
        """Obtiene FC de pulso y ECG desde registros ya guardados en MySQL."""
        if not self.disponible():
            self.conectar()

        consulta = """
            SELECT
                fecha_hora,
                bpm_pulso,
                bpm_ecg,
                calidad_pulso,
                calidad_ecg
            FROM registros
            WHERE fecha_hora BETWEEN %s AND %s
            ORDER BY fecha_hora ASC, id ASC
        """

        cursor = self.conexion.cursor(dictionary=True)
        try:
            cursor.execute(consulta, (inicio, termino))
            return cursor.fetchall()
        finally:
            cursor.close()

    def cerrar(self):
        try:
            if self.conexion is not None and self.conexion.is_connected():
                self.conexion.close()
        except Exception:
            pass
        self.conexion = None


# ============================================================
# Supervisión de entradas analógicas
# ============================================================
class AnalogInputMonitor:
    """Detecta una entrada analógica pegada a riel o prácticamente plana."""

    def __init__(
        self,
        nombre: str,
        puerto: str,
        ventana_s: float = DESCONEXION_VENTANA_S,
        fraccion_riel: float = DESCONEXION_FRACCION_RAIL,
        rango_plano: float = DESCONEXION_RANGO_PLANO,
        min_muestras: int = DESCONEXION_MIN_MUESTRAS,
        usar_plano: bool = True,
    ):
        self.nombre = nombre
        self.puerto = puerto
        self.ventana_s = ventana_s
        self.fraccion_riel = fraccion_riel
        self.rango_plano = rango_plano
        self.min_muestras = min_muestras
        self.usar_plano = usar_plano
        self.tiempos = deque()
        self.valores = deque()

    def reset(self):
        self.tiempos.clear()
        self.valores.clear()

    def update(self, tiempo_s: float, valor: float) -> bool:
        self.tiempos.append(float(tiempo_s))
        self.valores.append(float(valor))

        limite = tiempo_s - self.ventana_s
        while self.tiempos and self.tiempos[0] < limite:
            self.tiempos.popleft()
            self.valores.popleft()

        if len(self.valores) < self.min_muestras:
            return False

        datos = np.asarray(self.valores, dtype=float)
        en_riel = (datos <= ADC_RAIL_LOW) | (datos >= ADC_RAIL_HIGH)
        riel_sostenido = np.mean(en_riel) >= self.fraccion_riel
        plano = self.usar_plano and np.ptp(datos) <= self.rango_plano

        return bool(riel_sostenido or plano)


# ============================================================
# Lectura serial en hilo independiente
# ============================================================
class SerialWorker(QThread):
    muestra_recibida = pyqtSignal(float, float, float, float, int)
    conexion_abierta = pyqtSignal(str)
    conexion_perdida = pyqtSignal(str)

    def __init__(self, puerto: str, baudrate: int = BAUDRATE):
        super().__init__()
        self.puerto = puerto
        self.baudrate = baudrate
        self.activo = False
        self.ser = None
        self.origen_ms = None

    def run(self):
        try:
            self.ser = serial.Serial(self.puerto, self.baudrate, timeout=0.2)
            # Arduino UNO se reinicia al abrir el puerto serial.
            time.sleep(2.0)
            self.ser.reset_input_buffer()

            self.activo = True
            ultimo_paquete = time.monotonic()
            self.conexion_abierta.emit(self.puerto)

        except Exception as exc:
            self.conexion_perdida.emit(f"No se pudo abrir {self.puerto}: {exc}")
            return

        while self.activo:
            try:
                linea = self.ser.readline().decode("ascii", errors="ignore").strip()

                if not linea:
                    if time.monotonic() - ultimo_paquete > TIMEOUT_SERIAL_S:
                        if self.activo:
                            self.conexion_perdida.emit(
                                "No llegaron datos durante más de 3 segundos."
                            )
                        break
                    continue

                partes = linea.split(",")
                if len(partes) != 5:
                    # Se ignoran líneas incompletas durante el reinicio del Arduino.
                    continue

                tiempo_ms = float(partes[0])
                temperatura = float(partes[1])
                ppg = float(partes[2])
                ecg = float(partes[3])
                ntc_adc = int(float(partes[4]))

                if self.origen_ms is None:
                    self.origen_ms = tiempo_ms

                tiempo_s = (tiempo_ms - self.origen_ms) / 1000.0
                ultimo_paquete = time.monotonic()

                self.muestra_recibida.emit(tiempo_s, temperatura, ppg, ecg, ntc_adc)

            except (ValueError, UnicodeDecodeError):
                continue
            except Exception as exc:
                if self.activo:
                    self.conexion_perdida.emit(f"Error serial: {exc}")
                break

        self._cerrar_serial()

    def detener(self):
        self.activo = False
        self._cerrar_serial()
        self.wait(3000)

    def _cerrar_serial(self):
        try:
            if self.ser is not None and self.ser.is_open:
                self.ser.close()
        except Exception:
            pass


# ============================================================
# Filtro pasabanda en tiempo real
# ============================================================
class StreamingBandpass:
    def __init__(self, low_hz: float, high_hz: float, fs: float = FS, orden: int = 2):
        self.sos = butter(
            orden,
            [low_hz, high_hz],
            btype="bandpass",
            fs=fs,
            output="sos",
        )
        self.zi_base = sosfilt_zi(self.sos)
        self.zi = None

    def reset(self):
        self.zi = None

    def update(self, valor: float) -> float:
        x = np.array([float(valor)], dtype=float)

        if self.zi is None:
            self.zi = self.zi_base * x[0]

        salida, self.zi = sosfilt(self.sos, x, zi=self.zi)
        return float(salida[0])


class StreamingECGFilter:
    def __init__(
        self,
        fs: float = FS,
        hp_hz: float = ECG_HP_HZ,
        lp_hz: float = ECG_LP_HZ,
        notch_hz: float = ECG_NOTCH_HZ,
        notch_q: float = ECG_NOTCH_Q,
        mediana_muestras: int = ECG_MEDIANA_MUESTRAS,
    ):
        self.mediana_muestras = max(3, int(mediana_muestras))
        if self.mediana_muestras % 2 == 0:
            self.mediana_muestras += 1

        self.buffer_mediana = deque(maxlen=self.mediana_muestras)

        sos_hp = butter(2, hp_hz, btype="highpass", fs=fs, output="sos")
        sos_lp = butter(4, lp_hz, btype="lowpass", fs=fs, output="sos")

        b_notch, a_notch = iirnotch(notch_hz, notch_q, fs=fs)
        sos_notch = tf2sos(b_notch, a_notch)

        self.sos = np.vstack((sos_hp, sos_lp, sos_notch))
        self.zi_base = sosfilt_zi(self.sos)
        self.zi = None

    def reset(self):
        self.buffer_mediana.clear()
        self.zi = None

    def update(self, valor: float) -> float:
        self.buffer_mediana.append(float(valor))
        valor_mediana = float(np.median(self.buffer_mediana))

        x = np.array([valor_mediana], dtype=float)

        if self.zi is None:
            self.zi = self.zi_base * x[0]

        salida, self.zi = sosfilt(self.sos, x, zi=self.zi)
        return float(salida[0])


# ============================================================
# Detección de picos y BPM
# ============================================================
def detectar_picos(
    tiempos,
    senal,
    fs=FS,
    invertir=False,
    suavizado_s=0.15,
    factor_umbral=0.50,
    refractario_s=0.35,
):
    tiempos = np.asarray(tiempos, dtype=float)
    senal = np.asarray(senal, dtype=float)

    if len(senal) < int(3 * fs):
        return np.array([], dtype=int)

    ventana = max(3, int(suavizado_s * fs))
    if ventana % 2 == 0:
        ventana += 1

    kernel = np.ones(ventana, dtype=float) / ventana
    suavizada = np.convolve(senal, kernel, mode="same")

    analisis = -suavizada if invertir else suavizada
    umbral = np.mean(analisis) + factor_umbral * np.std(analisis)
    refractario = max(1, int(refractario_s * fs))

    indices = []
    inicio = ventana // 2
    fin = len(analisis) - ventana // 2

    for i in range(max(1, inicio), max(1, fin - 1)):
        es_maximo = (
            analisis[i] > analisis[i - 1]
            and analisis[i] >= analisis[i + 1]
        )

        if not es_maximo or analisis[i] <= umbral:
            continue

        if not indices:
            indices.append(i)
        elif i - indices[-1] > refractario:
            indices.append(i)
        elif analisis[i] > analisis[indices[-1]]:
            indices[-1] = i

    return np.asarray(indices, dtype=int)


def calcular_bpm_y_calidad(
    tiempos,
    senal,
    invertir=False,
    suavizado_s=0.15,
    factor_umbral=0.50,
    refractario_s=0.35,
):
    """Devuelve BPM, calidad, tiempos de picos y amplitudes de picos."""
    tiempos = np.asarray(tiempos, dtype=float)
    senal = np.asarray(senal, dtype=float)

    indices = detectar_picos(
        tiempos,
        senal,
        invertir=invertir,
        suavizado_s=suavizado_s,
        factor_umbral=factor_umbral,
        refractario_s=refractario_s,
    )

    if len(indices) < 2:
        return 0, "sin_senal", np.array([]), np.array([])

    tiempos_picos = tiempos[indices]
    valores_picos = senal[indices]

    intervalos = np.diff(tiempos_picos)
    validos = intervalos[(intervalos >= 0.33) & (intervalos <= 1.50)]

    if len(validos) == 0:
        return 0, "sin_senal", np.array([]), np.array([])

    bpm = int(round(60.0 / np.mean(validos)))

    if not (40 <= bpm <= 150):
        return 0, "sin_senal", np.array([]), np.array([])

    # Regularidad: CV bajo = señal regular; CV alto = irregular o inestable.
    cv = np.std(validos) / np.mean(validos) if len(validos) > 1 else 0.0
    calidad = "valida" if cv <= 0.15 else "irregular"

    return bpm, calidad, tiempos_picos, valores_picos


# ============================================================
# Ventana 2: búsqueda por fecha y hora
# ============================================================
class VentanaBusquedaRegistros(QMainWindow):
    """Módulo independiente que consulta MySQL y muestra coincidencias en tabla."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("CBM412 — Búsqueda de registros por fecha y hora")
        self.resize(1080, 520)
        self.setMinimumSize(900, 420)

        # Usa una conexión separada de la ventana de adquisición.
        self.db = DatabaseManager()
        self._construir_interfaz()

    def _construir_interfaz(self):
        central = QWidget()
        self.setCentralWidget(central)

        principal = QVBoxLayout(central)
        principal.setContentsMargins(12, 12, 12, 12)
        principal.setSpacing(10)

        texto = QLabel(
            "Seleccione un intervalo de fecha y hora. Se mostrarán los registros "
            "guardados en MySQL dentro de ese rango."
        )
        texto.setWordWrap(True)
        principal.addWidget(texto)

        controles = QHBoxLayout()
        controles.addWidget(QLabel("Inicio:"))

        self.fecha_inicio = QDateTimeEdit()
        self.fecha_inicio.setCalendarPopup(True)
        self.fecha_inicio.setDisplayFormat("yyyy-MM-dd HH:mm:ss")
        self.fecha_inicio.setDateTime(QDateTime.currentDateTime().addSecs(-3600))
        controles.addWidget(self.fecha_inicio)

        controles.addWidget(QLabel("Término:"))

        self.fecha_termino = QDateTimeEdit()
        self.fecha_termino.setCalendarPopup(True)
        self.fecha_termino.setDisplayFormat("yyyy-MM-dd HH:mm:ss")
        self.fecha_termino.setDateTime(QDateTime.currentDateTime())
        controles.addWidget(self.fecha_termino)

        self.btn_buscar = QPushButton("Buscar")
        self.btn_buscar.clicked.connect(self.buscar)
        controles.addWidget(self.btn_buscar)

        self.btn_ultima_hora = QPushButton("Última hora")
        self.btn_ultima_hora.clicked.connect(self.seleccionar_ultima_hora)
        controles.addWidget(self.btn_ultima_hora)

        self.btn_limpiar = QPushButton("Limpiar")
        self.btn_limpiar.clicked.connect(self.limpiar)
        controles.addWidget(self.btn_limpiar)

        controles.addStretch()
        principal.addLayout(controles)

        self.label_resultado = QLabel("Sin búsqueda realizada.")
        self.label_resultado.setStyleSheet("font-weight: bold; color: #404040;")
        principal.addWidget(self.label_resultado)

        self.tabla = QTableWidget(0, 7)
        self.tabla.setHorizontalHeaderLabels([
            "ID",
            "Fecha y hora",
            "Temperatura (°C)",
            "FC pulso (BPM)",
            "FC ECG (BPM)",
            "Calidad pulso",
            "Calidad ECG",
        ])
        self.tabla.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.tabla.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.tabla.setAlternatingRowColors(True)
        self.tabla.verticalHeader().setVisible(False)
        self.tabla.horizontalHeader().setSectionResizeMode(QHeaderView.Stretch)
        self.tabla.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeToContents)
        principal.addWidget(self.tabla, stretch=1)

    def seleccionar_ultima_hora(self):
        termino = QDateTime.currentDateTime()
        self.fecha_inicio.setDateTime(termino.addSecs(-3600))
        self.fecha_termino.setDateTime(termino)

    def limpiar(self):
        self.tabla.setRowCount(0)
        self.label_resultado.setText("Sin búsqueda realizada.")

    def buscar(self):
        inicio = self.fecha_inicio.dateTime().toPyDateTime()
        termino = self.fecha_termino.dateTime().toPyDateTime()

        if inicio > termino:
            QMessageBox.warning(
                self,
                "Rango inválido",
                "La fecha/hora de inicio debe ser anterior o igual a la fecha/hora de término.",
            )
            return

        try:
            registros = self.db.buscar_registros(inicio, termino)
        except Error as exc:
            QMessageBox.critical(
                self,
                "Error MySQL",
                "No se pudieron consultar los registros.\n\n"
                f"Detalle: {exc}\n\n"
                "Verifique que MySQL esté iniciado en XAMPP.",
            )
            return

        self.tabla.setRowCount(0)

        for fila, registro in enumerate(registros):
            self.tabla.insertRow(fila)

            fecha = registro["fecha_hora"]
            fecha_txt = fecha.strftime("%Y-%m-%d %H:%M:%S") if fecha else ""

            valores = [
                str(registro["id"]),
                fecha_txt,
                f'{float(registro["temperatura"]):.2f}',
                str(registro["bpm_pulso"]),
                str(registro["bpm_ecg"]),
                str(registro["calidad_pulso"]),
                str(registro["calidad_ecg"]),
            ]

            for columna, valor in enumerate(valores):
                item = QTableWidgetItem(valor)
                item.setTextAlignment(Qt.AlignCenter)
                self.tabla.setItem(fila, columna, item)

        self.label_resultado.setText(
            f"Registros encontrados: {len(registros)} | "
            f"Rango: {inicio:%Y-%m-%d %H:%M:%S} a {termino:%Y-%m-%d %H:%M:%S}"
        )

    def closeEvent(self, event):
        self.db.cerrar()
        event.accept()


# ============================================================
# Ventana 3: historial de frecuencia cardíaca
# ============================================================
class VentanaHistorialFC(QMainWindow):
    """
    Tercer módulo exigido por la pauta:
    grafica FC de pulso y FC de ECG usando solamente datos guardados en MySQL.
    """

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("CBM412 — Historial de frecuencia cardíaca")
        self.resize(1040, 620)
        self.setMinimumSize(820, 500)

        self.db = DatabaseManager()
        self._construir_interfaz()

    def _construir_interfaz(self):
        central = QWidget()
        self.setCentralWidget(central)

        principal = QVBoxLayout(central)
        principal.setContentsMargins(12, 12, 12, 12)
        principal.setSpacing(10)

        instrucciones = QLabel(
            "Seleccione un intervalo de fecha y hora. El gráfico usa exclusivamente "
            "las frecuencias cardíacas almacenadas en MySQL cada 10 segundos."
        )
        instrucciones.setWordWrap(True)
        principal.addWidget(instrucciones)

        controles = QHBoxLayout()
        controles.addWidget(QLabel("Inicio:"))

        self.fecha_inicio = QDateTimeEdit()
        self.fecha_inicio.setCalendarPopup(True)
        self.fecha_inicio.setDisplayFormat("yyyy-MM-dd HH:mm:ss")
        self.fecha_inicio.setDateTime(QDateTime.currentDateTime().addSecs(-3600))
        controles.addWidget(self.fecha_inicio)

        controles.addWidget(QLabel("Término:"))

        self.fecha_termino = QDateTimeEdit()
        self.fecha_termino.setCalendarPopup(True)
        self.fecha_termino.setDisplayFormat("yyyy-MM-dd HH:mm:ss")
        self.fecha_termino.setDateTime(QDateTime.currentDateTime())
        controles.addWidget(self.fecha_termino)

        self.btn_graficar = QPushButton("Graficar")
        self.btn_graficar.clicked.connect(self.graficar)
        controles.addWidget(self.btn_graficar)

        self.btn_ultima_hora = QPushButton("Última hora")
        self.btn_ultima_hora.clicked.connect(self.seleccionar_ultima_hora)
        controles.addWidget(self.btn_ultima_hora)

        self.btn_limpiar = QPushButton("Limpiar")
        self.btn_limpiar.clicked.connect(self.limpiar)
        controles.addWidget(self.btn_limpiar)

        controles.addStretch()
        principal.addLayout(controles)

        self.label_resultado = QLabel("Sin gráfica generada.")
        self.label_resultado.setStyleSheet("font-weight: bold; color: #404040;")
        principal.addWidget(self.label_resultado)

        self.grafico = pg.PlotWidget()
        self.grafico.setTitle(
            "Frecuencia cardíaca histórica desde MySQL",
            size="12pt",
        )
        self.grafico.setLabel("left", "Frecuencia cardíaca", units="BPM")
        self.grafico.setLabel("bottom", "Tiempo desde primer registro", units="min")
        self.grafico.showGrid(x=True, y=True, alpha=0.30)
        self.grafico.addLegend()

        self.curva_pulso = self.grafico.plot(
            [],
            [],
            pen=pg.mkPen(width=2),
            symbol="o",
            symbolSize=6,
            name="FC pulso",
        )

        self.curva_ecg = self.grafico.plot(
            [],
            [],
            pen=pg.mkPen(width=2),
            symbol="t",
            symbolSize=7,
            name="FC ECG",
        )

        principal.addWidget(self.grafico, stretch=1)

    def seleccionar_ultima_hora(self):
        termino = QDateTime.currentDateTime()
        self.fecha_inicio.setDateTime(termino.addSecs(-3600))
        self.fecha_termino.setDateTime(termino)

    def limpiar(self):
        self.curva_pulso.setData([], [])
        self.curva_ecg.setData([], [])
        self.label_resultado.setText("Sin gráfica generada.")

    def graficar(self):
        inicio = self.fecha_inicio.dateTime().toPyDateTime()
        termino = self.fecha_termino.dateTime().toPyDateTime()

        if inicio > termino:
            QMessageBox.warning(
                self,
                "Rango inválido",
                "La fecha/hora de inicio debe ser anterior o igual a la fecha/hora de término.",
            )
            return

        try:
            registros = self.db.buscar_frecuencias(inicio, termino)
        except Error as exc:
            QMessageBox.critical(
                self,
                "Error MySQL",
                "No se pudo obtener el historial de frecuencia cardíaca.\\n\\n"
                f"Detalle: {exc}\\n\\n"
                "Verifique que MySQL esté iniciado en XAMPP.",
            )
            return

        if not registros:
            self.limpiar()
            self.label_resultado.setText("No existen registros dentro del intervalo seleccionado.")
            return

        t0 = registros[0]["fecha_hora"]
        tiempo_min = []
        fc_pulso = []
        fc_ecg = []

        for registro in registros:
            fecha = registro["fecha_hora"]
            minutos = (fecha - t0).total_seconds() / 60.0
            tiempo_min.append(minutos)

            bpm_pulso = float(registro["bpm_pulso"])
            bpm_ecg = float(registro["bpm_ecg"])

            # BPM=0 representa un bloque sin cálculo confiable; se deja un hueco.
            fc_pulso.append(bpm_pulso if bpm_pulso > 0 else np.nan)
            fc_ecg.append(bpm_ecg if bpm_ecg > 0 else np.nan)

        self.curva_pulso.setData(tiempo_min, fc_pulso)
        self.curva_ecg.setData(tiempo_min, fc_ecg)

        if len(tiempo_min) > 1:
            self.grafico.setXRange(min(tiempo_min), max(tiempo_min), padding=0.05)

        valores_validos = [
            valor for valor in (fc_pulso + fc_ecg)
            if not np.isnan(valor)
        ]
        if valores_validos:
            minimo = max(0, min(valores_validos) - 10)
            maximo = max(valores_validos) + 10
            self.grafico.setYRange(minimo, maximo, padding=0.0)

        self.label_resultado.setText(
            f"Registros graficados: {len(registros)} | "
            f"Rango: {inicio:%Y-%m-%d %H:%M:%S} a {termino:%Y-%m-%d %H:%M:%S}"
        )

    def closeEvent(self, event):
        self.db.cerrar()
        event.accept()


# ============================================================
# Ventana principal
# ============================================================
class MonitorTresSenales(QMainWindow):
    def __init__(self):
        super().__init__()

        self.setWindowTitle("CBM412 — Monitor de Temperatura, Pulso y ECG + MySQL")
        self.resize(1180, 860)
        self.setMinimumSize(1000, 760)

        # Estado de conexión
        self.worker = None
        self.conectado = False
        self.desconexion_manual = False

        # Conexión MySQL/XAMPP
        self.db = DatabaseManager()
        self.ventana_busqueda = None
        self.ventana_historial = None

        # Filtros
        # PPG: ruta de filtrado que ya les está funcionando.
        self.filtro_ppg = StreamingBandpass(0.5, 5.0)

        # ECG: dos rutas deliberadamente distintas.
        # - Visual: limpia sin perder la forma global P-QRS-T.
        # - QRS: enfatiza complejos R para calcular BPM con más robustez.
        self.filtro_ecg = StreamingECGFilter()
        self.filtro_ecg_qrs = StreamingBandpass(
            ECG_QRS_LOW_HZ,
            ECG_QRS_HIGH_HZ,
            orden=2,
        )

        # Buffers de gráficos: se conservan 15 s para tener margen.
        maxlen = int(FS * 15)
        self.t = deque(maxlen=maxlen)
        self.temp = deque(maxlen=maxlen)
        self.ppg_filtrado = deque(maxlen=maxlen)
        self.ecg_filtrado = deque(maxlen=maxlen)
        self.ecg_qrs = deque(maxlen=maxlen)

        # Buffers de bloque no solapado de 10 s.
        self.bloque_inicio = None
        self.bloque_t = []
        self.bloque_temp = []
        self.bloque_ppg = []
        self.bloque_ecg = []
        self.bloque_ecg_qrs = []

        # Monitores de desconexión para A0, A1 y A2.
        # Temperatura no usa criterio de señal plana porque el NTC cambia lento.
        self.monitores_analogicos = {
            "temperatura": AnalogInputMonitor("Temperatura", "A0", usar_plano=False),
            "pulso": AnalogInputMonitor("Pulso APDS-9008", "A1"),
            "ecg": AnalogInputMonitor("ECG", "A2"),
        }
        self.analog_desconectada = {
            "temperatura": False,
            "pulso": False,
            "ecg": False,
        }

        self._construir_interfaz()
        self._conectar_mysql_inicio()

        self.timer_graficos = QTimer(self)
        self.timer_graficos.timeout.connect(self.actualizar_graficos)
        self.timer_graficos.start(50)  # 20 actualizaciones visuales por segundo

    # ------------------------------ Interfaz ------------------------------
    def _construir_interfaz(self):
        central = QWidget()
        self.setCentralWidget(central)

        principal = QVBoxLayout(central)
        principal.setContentsMargins(12, 12, 12, 12)
        principal.setSpacing(10)

        # Controles seriales
        fila_controles = QHBoxLayout()

        fila_controles.addWidget(QLabel("Puerto serial:"))

        self.combo_puertos = QComboBox()
        self.combo_puertos.setMinimumWidth(260)
        fila_controles.addWidget(self.combo_puertos)

        self.btn_actualizar = QPushButton("Actualizar puertos")
        self.btn_actualizar.clicked.connect(self.actualizar_puertos)
        fila_controles.addWidget(self.btn_actualizar)

        self.btn_conectar = QPushButton("Conectar")
        self.btn_conectar.setMinimumWidth(125)
        self.btn_conectar.clicked.connect(self.alternar_conexion)
        fila_controles.addWidget(self.btn_conectar)

        self.btn_busqueda = QPushButton("Buscar registros")
        self.btn_busqueda.clicked.connect(self.abrir_ventana_busqueda)
        fila_controles.addWidget(self.btn_busqueda)

        self.btn_historial = QPushButton("Historial FC")
        self.btn_historial.clicked.connect(self.abrir_ventana_historial)
        fila_controles.addWidget(self.btn_historial)

        fila_controles.addStretch()

        self.label_mysql = QLabel("● MySQL: comprobando")
        self.label_mysql.setStyleSheet("font-weight: bold; color: #5a5a5a;")
        fila_controles.addWidget(self.label_mysql)

        self.label_estado = QLabel("● Serial: desconectado")
        self.label_estado.setStyleSheet("font-weight: bold; color: #9b1c1c;")
        fila_controles.addWidget(self.label_estado)

        principal.addLayout(fila_controles)

        # ------------------------------------------------------------
        # Filas tipo "monitor multiparamétrico": gráfico a la izquierda,
        # tarjeta con el valor numérico grande a la derecha.
        # Esto reemplaza la fila de tarjetas que antes iba arriba de
        # los gráficos, separada de ellos.
        # ------------------------------------------------------------

        # --- Fila Temperatura ---
        self.graf_temp, self.curva_temp = self._crear_grafico(
            "Temperatura NTC en tiempo real",
            "Temperatura",
            "°C",
        )
        self.graf_temp.setYRange(15, 45)
        self.label_prom_temp = self._crear_tarjeta(
            "TEMPERATURA", "-- °C", color="#1d6fa5"
        )
        fila_temp = QHBoxLayout()
        fila_temp.addWidget(self.graf_temp, stretch=4)
        fila_temp.addWidget(self.label_prom_temp, stretch=1)
        principal.addLayout(fila_temp, stretch=2)

        # --- Fila Pulso (PPG) ---
        self.graf_ppg, self.curva_ppg = self._crear_grafico(
            "Pulso APDS-9008 filtrado en tiempo real",
            "Amplitud",
            "",
        )
        self.picos_ppg = pg.ScatterPlotItem(size=9, brush=pg.mkBrush(230, 70, 70))
        self.graf_ppg.addItem(self.picos_ppg)
        self.label_bpm_pulso = self._crear_tarjeta(
            "FC PULSO", "-- BPM", color="#1f9d55"
        )
        fila_ppg = QHBoxLayout()
        fila_ppg.addWidget(self.graf_ppg, stretch=4)
        fila_ppg.addWidget(self.label_bpm_pulso, stretch=1)
        principal.addLayout(fila_ppg, stretch=3)

        # --- Fila ECG ---
        self.graf_ecg, self.curva_ecg = self._crear_grafico(
            "ECG filtrado en tiempo real",
            "Amplitud",
            "",
        )
        self.picos_ecg = pg.ScatterPlotItem(size=9, brush=pg.mkBrush(230, 70, 70))
        self.graf_ecg.addItem(self.picos_ecg)
        self.label_bpm_ecg = self._crear_tarjeta(
            "FC ECG", "-- BPM", color="#c0392b"
        )
        fila_ecg = QHBoxLayout()
        fila_ecg.addWidget(self.graf_ecg, stretch=4)
        fila_ecg.addWidget(self.label_bpm_ecg, stretch=1)
        principal.addLayout(fila_ecg, stretch=3)

        self.label_calidad = QLabel(
            "Calidad pulso: sin_senal | Calidad ECG: sin_senal"
        )
        self.label_calidad.setAlignment(Qt.AlignCenter)
        self.label_calidad.setStyleSheet("padding: 6px; color: #404040;")
        principal.addWidget(self.label_calidad)

        self.actualizar_puertos()

    def _crear_tarjeta(self, titulo: str, valor: str, color: str = "#163e72") -> QFrame:
        """Tarjeta lateral con valor y texto de alerta inmediatamente debajo."""
        tarjeta = QFrame()
        tarjeta.setFrameShape(QFrame.StyledPanel)
        tarjeta.setMinimumWidth(175)
        tarjeta.setStyleSheet(
            "QFrame { border: 2px solid #6d7885; border-radius: 10px; "
            "background: #1c1c1c; }"
        )

        layout = QVBoxLayout(tarjeta)
        layout.setContentsMargins(10, 12, 10, 12)
        layout.setSpacing(8)

        label_titulo = QLabel(titulo)
        label_titulo.setAlignment(Qt.AlignCenter)
        label_titulo.setWordWrap(True)
        label_titulo.setStyleSheet(
            "font-weight: bold; color: #cfcfcf; font-size: 12px; "
            "letter-spacing: 1px;"
        )

        label_valor = QLabel(valor)
        label_valor.setAlignment(Qt.AlignCenter)
        label_valor.setStyleSheet(
            f"font-size: 28px; font-weight: bold; color: {color};"
        )

        label_alerta = QLabel("Esperando bloque de 10 s")
        label_alerta.setAlignment(Qt.AlignCenter)
        label_alerta.setWordWrap(True)
        label_alerta.setMinimumHeight(34)

        layout.addWidget(label_titulo)
        layout.addStretch(1)
        layout.addWidget(label_valor)
        layout.addWidget(label_alerta)
        layout.addStretch(1)

        tarjeta.valor = label_valor
        tarjeta.alerta = label_alerta
        tarjeta.color_base = color
        return tarjeta

    def _crear_grafico(self, titulo: str, eje_y: str, unidad: str):
        grafico = pg.PlotWidget()
        grafico.setTitle(titulo, size="11pt")
        grafico.setLabel("left", eje_y, units=unidad)
        grafico.setLabel("bottom", "Tiempo", units="s")
        grafico.showGrid(x=True, y=True, alpha=0.25)
        grafico.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)

        curva = grafico.plot(pen=pg.mkPen(width=2))
        return grafico, curva

    def _aplicar_alerta_visual(self, tarjeta: QFrame, texto: str, nivel: str):
        """Actualiza borde, color del valor y texto bajo el promedio/BPM."""
        estilos = {
            "espera": ("#6d7885", "#cfcfcf", tarjeta.color_base),
            "normal": ("#2fb36d", "#a8f0c4", tarjeta.color_base),
            "bajo": ("#3b9ddd", "#a7dcff", "#3b9ddd"),
            "alto": ("#e74c3c", "#ffb1aa", "#e74c3c"),
            "irregular": ("#e5a323", "#ffe2a6", "#e5a323"),
            "sin_senal": ("#e5a323", "#ffe2a6", "#e5a323"),
            "desconectado": ("#e74c3c", "#ffb1aa", "#e74c3c"),
        }
        borde, texto_color, valor_color = estilos.get(nivel, estilos["espera"])

        tarjeta.setStyleSheet(
            f"QFrame {{ border: 2px solid {borde}; border-radius: 10px; "
            "background: #1c1c1c; }"
        )
        tarjeta.valor.setStyleSheet(
            f"font-size: 28px; font-weight: bold; color: {valor_color};"
        )
        tarjeta.alerta.setText(texto)
        tarjeta.alerta.setStyleSheet(
            f"font-size: 12px; font-weight: bold; color: {texto_color};"
        )

    def _actualizar_alertas_fisiologicas(
        self,
        temperatura: float,
        bpm_pulso: int,
        calidad_pulso: str,
        bpm_ecg: int,
        calidad_ecg: str,
    ):
        # Temperatura
        if self.analog_desconectada["temperatura"]:
            self.label_prom_temp.valor.setText("-- °C")
            self._aplicar_alerta_visual(
                self.label_prom_temp,
                "Entrada A0 desconectada",
                "desconectado",
            )
        elif temperatura < TEMP_BAJA_C:
            self._aplicar_alerta_visual(
                self.label_prom_temp,
                "Temperatura baja",
                "bajo",
            )
        elif temperatura > TEMP_ALTA_C:
            self._aplicar_alerta_visual(
                self.label_prom_temp,
                "Temperatura alta",
                "alto",
            )
        else:
            self._aplicar_alerta_visual(
                self.label_prom_temp,
                "Temperatura en rango",
                "normal",
            )

        # Pulso PPG
        if self.analog_desconectada["pulso"]:
            self.label_bpm_pulso.valor.setText("-- BPM")
            self._aplicar_alerta_visual(
                self.label_bpm_pulso,
                "Entrada A1 desconectada",
                "desconectado",
            )
        elif bpm_pulso <= 0 or calidad_pulso == "sin_senal":
            self._aplicar_alerta_visual(
                self.label_bpm_pulso,
                "Sin señal de pulso",
                "sin_senal",
            )
        elif bpm_pulso < FC_BAJA_BPM:
            self._aplicar_alerta_visual(
                self.label_bpm_pulso,
                "Frecuencia baja",
                "bajo",
            )
        elif bpm_pulso > FC_ALTA_BPM:
            self._aplicar_alerta_visual(
                self.label_bpm_pulso,
                "Frecuencia alta",
                "alto",
            )
        elif calidad_pulso == "irregular":
            self._aplicar_alerta_visual(
                self.label_bpm_pulso,
                "Ritmo irregular",
                "irregular",
            )
        else:
            self._aplicar_alerta_visual(
                self.label_bpm_pulso,
                "Frecuencia en rango",
                "normal",
            )

        # ECG
        if self.analog_desconectada["ecg"]:
            self.label_bpm_ecg.valor.setText("-- BPM")
            self._aplicar_alerta_visual(
                self.label_bpm_ecg,
                "Entrada A2 desconectada",
                "desconectado",
            )
        elif bpm_ecg <= 0 or calidad_ecg == "sin_senal":
            self._aplicar_alerta_visual(
                self.label_bpm_ecg,
                "Sin señal ECG",
                "sin_senal",
            )
        elif bpm_ecg < FC_BAJA_BPM:
            self._aplicar_alerta_visual(
                self.label_bpm_ecg,
                "Frecuencia baja",
                "bajo",
            )
        elif bpm_ecg > FC_ALTA_BPM:
            self._aplicar_alerta_visual(
                self.label_bpm_ecg,
                "Frecuencia alta",
                "alto",
            )
        elif calidad_ecg == "irregular":
            self._aplicar_alerta_visual(
                self.label_bpm_ecg,
                "Ritmo irregular",
                "irregular",
            )
        else:
            self._aplicar_alerta_visual(
                self.label_bpm_ecg,
                "Frecuencia en rango",
                "normal",
            )

    def _actualizar_desconexion_analogica(
        self,
        tiempo_s: float,
        ntc_adc: int,
        ppg_raw: float,
        ecg_raw: float,
    ):
        """Genera una sola ventana emergente por evento de desconexión."""
        entradas = {
            "temperatura": (ntc_adc, self.label_prom_temp),
            "pulso": (ppg_raw, self.label_bpm_pulso),
            "ecg": (ecg_raw, self.label_bpm_ecg),
        }

        entradas_desconectadas = []
        for clave, (valor, tarjeta) in entradas.items():
            monitor = self.monitores_analogicos[clave]
            desconectada_ahora = monitor.update(tiempo_s, valor)
            estaba_desconectada = self.analog_desconectada[clave]

            if desconectada_ahora and not estaba_desconectada:
                self.analog_desconectada[clave] = True
                entradas_desconectadas.append((monitor.nombre, monitor.puerto))
                self._aplicar_alerta_visual(
                    tarjeta,
                    f"Entrada {monitor.puerto} desconectada",
                    "desconectado",
                )

            elif not desconectada_ahora and estaba_desconectada:
                self.analog_desconectada[clave] = False
                self._aplicar_alerta_visual(
                    tarjeta,
                    "Señal reconectada; esperando bloque",
                    "espera",
                )

        if entradas_desconectadas:
            detalle = "\n".join(
                f"• {nombre}: puerto analógico {puerto}"
                for nombre, puerto in entradas_desconectadas
            )
            self.label_calidad.setText(
                "ALERTA: entrada analógica desconectada."
            )
            self.label_calidad.setStyleSheet(
                "padding: 6px; color: #b51e2e; font-weight: bold;"
            )
            QMessageBox.critical(
                self,
                "Entrada analógica desconectada",
                "Se detectó una desconexión o una entrada analógica sin señal estable:\n\n"
                f"{detalle}\n\n"
                "Revise el cable de señal, la conexión a GND y el sensor/simulador.",
            )

    def abrir_ventana_busqueda(self):
        """Abre la segunda ventana exigida por la pauta."""
        if self.ventana_busqueda is None:
            self.ventana_busqueda = VentanaBusquedaRegistros(self)

        self.ventana_busqueda.show()
        self.ventana_busqueda.raise_()
        self.ventana_busqueda.activateWindow()

    def abrir_ventana_historial(self):
        """Abre el tercer módulo: gráfico histórico de FC desde MySQL."""
        if self.ventana_historial is None:
            self.ventana_historial = VentanaHistorialFC(self)

        self.ventana_historial.show()
        self.ventana_historial.raise_()
        self.ventana_historial.activateWindow()

    # ------------------------------- MySQL --------------------------------
    def _conectar_mysql_inicio(self):
        try:
            self.db.conectar()
            self.label_mysql.setText("● MySQL: conectado")
            self.label_mysql.setStyleSheet(
                "font-weight: bold; color: #16743d;"
            )
        except Error as exc:
            self.label_mysql.setText("● MySQL: no conectado")
            self.label_mysql.setStyleSheet(
                "font-weight: bold; color: #9b1c1c;"
            )
            QMessageBox.warning(
                self,
                "MySQL no disponible",
                "La interfaz puede mostrar señales, pero no podrá guardar registros.\n\n"
                f"Detalle: {exc}\n\n"
                "Verifique que MySQL esté iniciado en XAMPP y que exista la base "
                "'electromedicina' con la tabla 'registros'.",
            )

    # --------------------------- Conexión serial --------------------------
    def actualizar_puertos(self):
        self.combo_puertos.clear()

        for puerto in serial.tools.list_ports.comports():
            texto = f"{puerto.device} — {puerto.description}"
            self.combo_puertos.addItem(texto, puerto.device)

        if self.combo_puertos.count() == 0:
            self.combo_puertos.addItem("No se encontraron puertos", "")

    def alternar_conexion(self):
        if self.conectado:
            self.desconectar()
        else:
            self.conectar()

    def conectar(self):
        puerto = self.combo_puertos.currentData()

        if not puerto:
            QMessageBox.warning(self, "Puerto serial", "Seleccione un puerto válido.")
            return

        self.reiniciar_adquisicion()

        self.desconexion_manual = False
        self.worker = SerialWorker(puerto, BAUDRATE)
        self.worker.muestra_recibida.connect(self.recibir_muestra)
        self.worker.conexion_abierta.connect(self.conexion_abierta)
        self.worker.conexion_perdida.connect(self.conexion_perdida)
        self.worker.start()

    def conexion_abierta(self, puerto: str):
        self.conectado = True
        self.btn_conectar.setText("Desconectar")
        self.btn_conectar.setStyleSheet(
            "background: #b51e2e; color: white; font-weight: bold;"
        )
        self.combo_puertos.setEnabled(False)
        self.btn_actualizar.setEnabled(False)
        self.label_estado.setText(f"● Serial: conectado a {puerto}")
        self.label_estado.setStyleSheet("font-weight: bold; color: #16743d;")

    def desconectar(self):
        self.desconexion_manual = True

        if self.worker is not None:
            self.worker.detener()
            self.worker = None

        self._estado_desconectado()

    def conexion_perdida(self, detalle: str):
        if self.desconexion_manual:
            return

        if self.worker is not None:
            self.worker.detener()
            self.worker = None

        estaba_conectado = self.conectado
        self._estado_desconectado()

        if estaba_conectado:
            QMessageBox.critical(
                self,
                "Conexión serial perdida",
                "Se perdió la comunicación con Arduino.\n\n"
                f"Detalle: {detalle}\n\n"
                "Revise el cable USB, el puerto seleccionado y que el Monitor Serial "
                "de Arduino IDE esté cerrado.",
            )

    def _estado_desconectado(self):
        self.conectado = False
        self.btn_conectar.setText("Conectar")
        self.btn_conectar.setStyleSheet("")
        self.combo_puertos.setEnabled(True)
        self.btn_actualizar.setEnabled(True)
        self.label_estado.setText("● Serial: desconectado")
        self.label_estado.setStyleSheet("font-weight: bold; color: #9b1c1c;")

    # -------------------------- Procesamiento -----------------------------
    def reiniciar_adquisicion(self):
        self.filtro_ppg.reset()
        self.filtro_ecg.reset()
        self.filtro_ecg_qrs.reset()

        self.t.clear()
        self.temp.clear()
        self.ppg_filtrado.clear()
        self.ecg_filtrado.clear()
        self.ecg_qrs.clear()

        self.bloque_inicio = None
        self.bloque_t.clear()
        self.bloque_temp.clear()
        self.bloque_ppg.clear()
        self.bloque_ecg.clear()
        self.bloque_ecg_qrs.clear()

        self.curva_temp.setData([], [])
        self.curva_ppg.setData([], [])
        self.curva_ecg.setData([], [])
        self.picos_ppg.setData([], [])
        self.picos_ecg.setData([], [])

        for monitor in self.monitores_analogicos.values():
            monitor.reset()
        for clave in self.analog_desconectada:
            self.analog_desconectada[clave] = False

        self.label_prom_temp.valor.setText("-- °C")
        self.label_bpm_pulso.valor.setText("-- BPM")
        self.label_bpm_ecg.valor.setText("-- BPM")
        self._aplicar_alerta_visual(
            self.label_prom_temp, "Esperando bloque de 10 s", "espera"
        )
        self._aplicar_alerta_visual(
            self.label_bpm_pulso, "Esperando bloque de 10 s", "espera"
        )
        self._aplicar_alerta_visual(
            self.label_bpm_ecg, "Esperando bloque de 10 s", "espera"
        )
        self.label_calidad.setText(
            "Calidad pulso: sin_senal | Calidad ECG: sin_senal"
        )
        self.label_calidad.setStyleSheet("padding: 6px; color: #404040;")

    def recibir_muestra(self, t, temperatura, ppg_raw, ecg_raw, ntc_adc):
        self._actualizar_desconexion_analogica(t, ntc_adc, ppg_raw, ecg_raw)

        ppg_f = self.filtro_ppg.update(ppg_raw)

        # ECG visual filtrado y ruta QRS independiente para FC.
        ecg_f = self.filtro_ecg.update(ecg_raw)
        ecg_qrs = self.filtro_ecg_qrs.update(ecg_f)

        self.t.append(t)
        self.temp.append(temperatura)
        self.ppg_filtrado.append(ppg_f)
        self.ecg_filtrado.append(ecg_f)
        self.ecg_qrs.append(ecg_qrs)

        if self.bloque_inicio is None:
            self.bloque_inicio = t

        self.bloque_t.append(t)
        self.bloque_temp.append(temperatura)
        self.bloque_ppg.append(ppg_f)
        self.bloque_ecg.append(ecg_f)
        self.bloque_ecg_qrs.append(ecg_qrs)

        if t - self.bloque_inicio >= BLOQUE_CALCULO_S:
            self.calcular_bloque_10s()

            # El paquete actual inicia el siguiente bloque para evitar huecos.
            self.bloque_inicio = t
            self.bloque_t = [t]
            self.bloque_temp = [temperatura]
            self.bloque_ppg = [ppg_f]
            self.bloque_ecg = [ecg_f]
            self.bloque_ecg_qrs = [ecg_qrs]

    def calcular_bloque_10s(self):
        if len(self.bloque_t) < int(FS * 3):
            return

        promedio_temp = float(np.mean(self.bloque_temp))

        bpm_ppg, calidad_ppg, _, _ = calcular_bpm_y_calidad(
            self.bloque_t,
            self.bloque_ppg,
            invertir=PPG_INVERTIR_PICOS,
        )

        bpm_ecg, calidad_ecg, _, _ = calcular_bpm_y_calidad(
            self.bloque_t,
            self.bloque_ecg_qrs,
            invertir=ECG_INVERTIR_PICOS,
            suavizado_s=ECG_SUAVIZADO_S,
            factor_umbral=ECG_FACTOR_UMBRAL,
            refractario_s=ECG_REFRACTARIO_S,
        )

        # Si una entrada fue declarada desconectada, no se presenta una FC
        # calculada desde ruido ni se guarda como señal válida.
        if self.analog_desconectada["pulso"]:
            bpm_ppg, calidad_ppg = 0, "sin_senal"
        if self.analog_desconectada["ecg"]:
            bpm_ecg, calidad_ecg = 0, "sin_senal"

        self.label_prom_temp.valor.setText(f"{promedio_temp:.2f} °C")
        self.label_bpm_pulso.valor.setText(
            f"{bpm_ppg} BPM" if bpm_ppg > 0 else "-- BPM"
        )
        self.label_bpm_ecg.valor.setText(
            f"{bpm_ecg} BPM" if bpm_ecg > 0 else "-- BPM"
        )
        self._actualizar_alertas_fisiologicas(
            promedio_temp,
            bpm_ppg,
            calidad_ppg,
            bpm_ecg,
            calidad_ecg,
        )
        self.label_calidad.setText(
            f"Calidad pulso: {calidad_ppg} | Calidad ECG: {calidad_ecg}"
        )
        self.label_calidad.setStyleSheet("padding: 6px; color: #404040;")

        # La fecha/hora corresponde al término del bloque de adquisición.
        fecha_hora = datetime.now().replace(microsecond=0)

        try:
            # Si MySQL se reinició durante la ejecución, intenta reconectar.
            if not self.db.disponible():
                self.db.conectar()
                self.label_mysql.setText("● MySQL: conectado")
                self.label_mysql.setStyleSheet(
                    "font-weight: bold; color: #16743d;"
                )

            self.db.guardar_registro(
                fecha_hora=fecha_hora,
                temperatura=promedio_temp,
                bpm_pulso=bpm_ppg,
                bpm_ecg=bpm_ecg,
                calidad_pulso=calidad_ppg,
                calidad_ecg=calidad_ecg,
            )

            print(
                f"[MySQL OK] {fecha_hora} | "
                f"Temp={promedio_temp:.2f} °C | "
                f"Pulso={bpm_ppg} BPM ({calidad_ppg}) | "
                f"ECG={bpm_ecg} BPM ({calidad_ecg})"
            )

        except Error as exc:
            self.label_mysql.setText("● MySQL: error al guardar")
            self.label_mysql.setStyleSheet(
                "font-weight: bold; color: #9b1c1c;"
            )
            print(f"[MySQL ERROR] {exc}")

    # -------------------------- Actualización visual ----------------------
    def actualizar_graficos(self):
        if len(self.t) < 3:
            return

        t = np.asarray(self.t, dtype=float)
        temp = np.asarray(self.temp, dtype=float)
        ppg = np.asarray(self.ppg_filtrado, dtype=float)
        ecg = np.asarray(self.ecg_filtrado, dtype=float)
        ecg_qrs = np.asarray(self.ecg_qrs, dtype=float)

        t_max = t[-1]
        t_min = max(0.0, t_max - VENTANA_GRAFICA_S)
        mascara = t >= t_min

        t_v = t[mascara]
        temp_v = temp[mascara]
        ppg_v = ppg[mascara]
        ecg_v = ecg[mascara]
        ecg_qrs_v = ecg_qrs[mascara]

        self.curva_temp.setData(t_v, temp_v)
        self.curva_ppg.setData(t_v, ppg_v)
        self.curva_ecg.setData(t_v, ecg_v)

        self.graf_temp.setXRange(t_min, t_max, padding=0)
        self.graf_ppg.setXRange(t_min, t_max, padding=0)
        self.graf_ecg.setXRange(t_min, t_max, padding=0)

        # Picos visibles: se recalculan sobre la ventana que está en pantalla.
        if len(t_v) >= int(FS * 3):
            idx_ppg = detectar_picos(t_v, ppg_v, invertir=PPG_INVERTIR_PICOS)
            idx_ecg = detectar_picos(
                t_v,
                ecg_qrs_v,
                invertir=ECG_INVERTIR_PICOS,
                suavizado_s=ECG_SUAVIZADO_S,
                factor_umbral=ECG_FACTOR_UMBRAL,
                refractario_s=ECG_REFRACTARIO_S,
            )

            self.picos_ppg.setData(
                t_v[idx_ppg] if len(idx_ppg) else [],
                ppg_v[idx_ppg] if len(idx_ppg) else [],
            )
            self.picos_ecg.setData(
                t_v[idx_ecg] if len(idx_ecg) else [],
                ecg_v[idx_ecg] if len(idx_ecg) else [],
            )
        else:
            self.picos_ppg.setData([], [])
            self.picos_ecg.setData([], [])

    def closeEvent(self, event):
        self.desconexion_manual = True
        if self.worker is not None:
            self.worker.detener()
            self.worker = None
        self.db.cerrar()
        event.accept()


if __name__ == "__main__":
    app = QApplication(sys.argv)

    app.setStyleSheet(
        """
        QMainWindow { background: #f3f5f7; }
        QLabel { color: #242424; }
        QComboBox, QPushButton {
            padding: 6px 10px;
            border: 1px solid #b4b4b4;
            border-radius: 5px;
            background: white;
        }
        QPushButton:hover { background: #e9eef6; }
        """
    )

    ventana = MonitorTresSenales()
    ventana.show()
    sys.exit(app.exec_())
