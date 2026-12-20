# Operación y Despliegue — Oracle Cloud Always Free (ARM64)

Guía rápida para operar `meta-growth-suite` a costo \$0 en una VM **Ubuntu Server ARM64** (`VM.Standard.A1.Flex`) con `systemd`.

---

## 1. Aprovisionamiento inicial

```bash
# Clona o copia el proyecto en /home/ubuntu/meta-growth-suite
cd /home/ubuntu/meta-growth-suite

# Ejecuta el script idempotente
bash deploy/setup_oracle.sh

# Configura credenciales reales y protege el archivo
cp .env.example .env
nano .env
chmod 600 .env

# Verifica conectividad real (solo lectura)
.venv/bin/cli check --online
```

> **Nota de seguridad:** Las unidades `systemd` asumen `User=ubuntu`, `Group=ubuntu` y `WorkingDirectory=/home/ubuntu/meta-growth-suite`. Ajústalas antes de copiarlas si usas otro usuario o ruta.

---

## 2. Instalar y activar timers `systemd`

```bash
sudo cp deploy/systemd/meta-growth-*.service /etc/systemd/system/
sudo cp deploy/systemd/meta-growth-*.timer /etc/systemd/system/
sudo systemctl daemon-reload

sudo systemctl enable --now meta-growth-monitor.timer
sudo systemctl enable --now meta-growth-backup.timer

# Confirmar programación activa
systemctl list-timers 'meta-growth-*'
```

Ejecución manual bajo demanda:

```bash
sudo systemctl start meta-growth-monitor.service
sudo systemctl start meta-growth-backup.service
```

---

## 3. Consultar logs con `journalctl`

```bash
# Monitor de costos (cada 6 h, salida JSON)
journalctl -u meta-growth-monitor.service -n 50 --no-pager

# Respaldos diarios SQLite WAL (retención 14 días)
journalctl -u meta-growth-backup.service -n 50 --no-pager

# Seguir logs en vivo
journalctl -fu meta-growth-monitor.service
```

---

## 4. Restaurar un respaldo de SQLite WAL

1. Detener temporalmente los timers para evitar escrituras concurrentes:
   ```bash
   sudo systemctl stop meta-growth-monitor.timer meta-growth-backup.timer
   ```
2. Listar respaldos disponibles en `backups/` y elegir el archivo deseado:
   ```bash
   ls -lh backups/meta_growth_*.db
   ```
3. Respaldar el estado actual (por seguridad), limpiar `-wal`/`-shm` y restaurar:
   ```bash
   mv data/meta_growth.db data/meta_growth.db.broken.$(date +%s)
   rm -f data/meta_growth.db-wal data/meta_growth.db-shm
   cp backups/meta_growth_YYYYMMDD_HHMMSS.db data/meta_growth.db
   ```
4. Verificar integridad y reactivar timers:
   ```bash
   sqlite3 data/meta_growth.db "PRAGMA integrity_check;"
   .venv/bin/cli check --offline
   sudo systemctl start meta-growth-monitor.timer meta-growth-backup.timer
   ```

---

## 5. Notas operativas

- Verifica que `DEFAULT_CURRENCY` en `.env` coincida con la moneda de tu cuenta publicitaria (`META_AD_ACCOUNT_ID`) antes de lanzar campañas reales.
- Ningún timer ejecuta `cli publish` ni `cli launch`; solo monitorean métricas en modo lectura (`GET /insights`) y respaldan SQLite en caliente (`.backup`).

---

## 6. Operación local en Fedora (`systemd --user`)

Mientras el despliegue en VPS (Oracle Cloud / GCP) permanece pospuesto, el proyecto opera localmente en Fedora con unidades `systemd --user` instaladas en `~/.config/systemd/user/` —sin `sudo` y sin modificar las plantillas VPS de `deploy/systemd/`.

- **Unidades instaladas:**
  - `~/.config/systemd/user/meta-growth-monitor.service` + `.timer` (`OnCalendar=00/6:00:00`, `RandomizedDelaySec=300`, `Persistent=true`).
  - `~/.config/systemd/user/meta-growth-backup.service` + `.timer` (`OnCalendar=*-*-* 03:30:00`, `RandomizedDelaySec=600`, `Persistent=true`).
- **Comportamiento en laptop (`Persistent=true`):** si el equipo está suspendido o apagado a la hora programada, la ejecución pendiente se dispara automáticamente en el siguiente arranque o inicio de sesión.
  - Opcional: si deseas que los timers corran incluso sin sesión gráfica abierta, ejecuta una sola vez:
    ```bash
    loginctl enable-linger "$USER"
    ```
- **Respaldo en caliente sin binario `sqlite3`:** como Fedora puede no incluir el CLI `sqlite3`, la unidad local usa `.venv/bin/python` con la API estándar `sqlite3.Connection.backup()` (`timeout=5.0`) para respaldar SQLite en modo WAL y rotar archivos `backups/meta_growth_*.db` con más de 14 días.

Comandos rápidos (sin `sudo`):

```bash
# Ver próxima ejecución de los timers locales
systemctl --user list-timers 'meta-growth*'

# Ejecución manual bajo demanda
systemctl --user start meta-growth-backup.service
systemctl --user start meta-growth-monitor.service

# Consultar logs
journalctl --user -u meta-growth-monitor.service -n 50 --no-pager
journalctl --user -u meta-growth-backup.service -n 50 --no-pager

# Verificar integridad de un respaldo usando Python
.venv/bin/python -c "import sqlite3; c=sqlite3.connect('data/meta_growth.db'); print(c.execute('PRAGMA integrity_check;').fetchone()[0])"
```
