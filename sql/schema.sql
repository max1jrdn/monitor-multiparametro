-- ============================================================
-- Monitor multiparamétrico — esquema de base de datos
-- Electromedicina III (CBM412)
--
-- Reproduce la tabla usada en el proyecto original.
-- Uso:  mysql -u root -p < sql/schema.sql
-- ============================================================

CREATE DATABASE IF NOT EXISTS electromedicina
    DEFAULT CHARACTER SET utf8mb4
    DEFAULT COLLATE utf8mb4_general_ci;

USE electromedicina;

-- ------------------------------------------------------------
-- Tabla: registros
--
-- Una fila por bloque de 10 segundos de monitoreo. No se guardan
-- las muestras crudas (200 Hz), solo los parámetros derivados:
-- almacenar la forma de onda completa generaría del orden de 2000
-- filas por segundo sin aportar información al historial.
-- ------------------------------------------------------------
CREATE TABLE IF NOT EXISTS registros (
    -- Identificador interno autoincremental, usado como PRIMARY KEY.
    -- No se usa fecha_hora como clave primaria porque dos bloques
    -- podrían compartir el mismo segundo al reiniciar la adquisición.
    id              INT(11)         NOT NULL AUTO_INCREMENT,

    -- Instante de cierre del bloque de 10 s.
    fecha_hora      DATETIME        NOT NULL,

    -- Temperatura corporal en grados Celsius (NTC en A0).
    temperatura     FLOAT           NOT NULL,

    -- Frecuencia cardíaca estimada desde PPG (A1), en lpm.
    bpm_pulso       INT(11)         NOT NULL DEFAULT 0,

    -- Frecuencia cardíaca estimada desde ECG (A2), en lpm.
    -- Se guarda separada de bpm_pulso a propósito: la discrepancia
    -- entre ambas vías es información diagnóstica y se perdería
    -- al promediarlas.
    bpm_ecg         INT(11)         NOT NULL DEFAULT 0,

    -- Calidad de cada estimación, decidida por el coeficiente de
    -- variación de los intervalos entre picos:
    --   'valida'     CV <= 0,15
    --   'irregular'  CV >  0,15
    --   'sin_senal'  menos de 2 picos, o BPM fuera de 40–150 lpm
    calidad_pulso   VARCHAR(20)     NOT NULL DEFAULT 'sin_senal',
    calidad_ecg     VARCHAR(20)     NOT NULL DEFAULT 'sin_senal',

    PRIMARY KEY (id),

    -- Las dos consultas de la aplicación (buscar_registros y
    -- buscar_frecuencias) filtran por rango de fecha_hora y ordenan
    -- por fecha_hora, id. Este índice evita el escaneo completo de
    -- la tabla a medida que crece el historial.
    KEY idx_fecha_hora (fecha_hora)
) ENGINE = InnoDB
  DEFAULT CHARSET = utf8mb4
  COLLATE = utf8mb4_general_ci;
