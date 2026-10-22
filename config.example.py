"""
Plantilla de configuración local.

Copiar este archivo como config.py y ajustar los valores a la instalación
propia. config.py está en .gitignore: no se sube al repositorio.

    cp config.example.py config.py
"""

# --- Conexión MySQL -------------------------------------------------
# Valores típicos de una instalación XAMPP recién instalada.
# En cualquier equipo que no sea de desarrollo local, usar un usuario
# dedicado con contraseña y permisos limitados a esta base de datos.
DB_HOST = "127.0.0.1"
DB_PORT = 3306
DB_USER = "root"
DB_PASSWORD = ""
DB_NAME = "electromedicina"

# --- Red eléctrica --------------------------------------------------
# Frecuencia de la red local, usada por el filtro notch del ECG.
# Chile: 50 Hz. Países con red de 60 Hz deben cambiar este valor.
FRECUENCIA_RED_HZ = 50.0
