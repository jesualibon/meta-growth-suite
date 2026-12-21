# Guía operativa — Despliegue en Azure for Students

Checklist paso a paso para desplegar **Growth Suite** en una VM Ubuntu de **Azure for Students** sin exponer el puerto `8000` ni subir secretos al repositorio.

---

## 1. Crear la VM y controles de costo en Azure

- **Imagen:** Ubuntu Server LTS (22.04 o 24.04).
- **Tamaño en cuota gratuita:**
  - `Standard_B2pts_v2` (ARM64), o
  - `Standard_B1s` (x86_64).
- **Disco:** disco estándar pequeño (`Standard SSD` o `Standard HDD`, `30 GiB`–`64 GiB` dentro del límite gratuito).
- **Autenticación SSH:** usar llave pública SSH (desactivar login con contraseña).
- **Firewall / NSG (Network Security Group):**
  - Permitir **SSH (`22`)** restringido a tu IP pública.
  - **NO abrir el puerto `8000`.**
  - Si eliges **Cloudflare Tunnel** (recomendado): no necesitas abrir `80` ni `443`.
  - Si eliges **Caddy**: abrir únicamente `80` y `443`.
- **Alertas de presupuesto:** en *Cost Management → Budgets*, crear una alerta con notificaciones al **25%**, **50%** y **75%** del crédito disponible.

---

## 2. Clonar y aprovisionar la VM

Conéctate por SSH a la VM y ejecuta:

```bash
sudo mkdir -p /opt/growth-suite
sudo chown "$USER":"$USER" /opt/growth-suite
git clone https://github.com/jesualibon/meta-growth-suite.git /opt/growth-suite
cd /opt/growth-suite
bash deploy/azure/setup_vm.sh
```

El script `setup_vm.sh` es idempotente: instala `python3`, `python3-venv`, `ffmpeg` y `sqlite3`, crea `.venv`, instala el paquete en modo editable y prepara `data/` y `backups/` sin modificar credenciales.

---

## 3. Transferir `.env` y la base SQLite por `scp` (nunca por Git)

Desde tu equipo local (reemplaza `<AZURE_USER>`, `<VM_IP>` y la ruta local):

```bash
scp .env <AZURE_USER>@<VM_IP>:/opt/growth-suite/.env
scp data/meta_growth.db <AZURE_USER>@<VM_IP>:/opt/growth-suite/data/meta_growth.db
```

En la VM, aplica permisos estrictos:

```bash
chmod 600 /opt/growth-suite/.env
chmod 600 /opt/growth-suite/data/meta_growth.db
```

---

## 4. Configurar HTTP Basic Auth antes de exponer el panel

Edita `/opt/growth-suite/.env` y define credenciales fuertes antes de levantar el túnel o proxy:

```env
WEB_AUTH_USERNAME=<usuario_unico>
WEB_AUTH_PASSWORD=<contrasena_larga_y_aleatoria>
```

- Con ambas variables configuradas, **todas** las rutas del panel exigen autenticación HTTP Basic (incluso en `127.0.0.1`).
- Si faltan credenciales y alguien intenta iniciar `cli web` fuera de `127.0.0.1`/`localhost`, el arranque se bloquea en modo *fail-closed*.

---

## 5. Activar el servicio `systemd` del panel web

```bash
sudo cp /opt/growth-suite/deploy/azure/growth-suite-web.service.example \
  /etc/systemd/system/growth-suite-web.service
sudo nano /etc/systemd/system/growth-suite-web.service  # Ajusta <AZURE_USER> y rutas
sudo systemctl daemon-reload
sudo systemctl enable --now growth-suite-web.service
sudo systemctl status growth-suite-web.service --no-pager
```

Verifica localmente en la VM que el servicio responde en `127.0.0.1:8000` (debe devolver `401` si Basic Auth está activo):

```bash
curl -s -o /dev/null -w "%{http_code}\n" http://127.0.0.1:8000/
```

---

## 6. Exponer el panel de forma segura

### Opción A (Recomendada): Cloudflare Tunnel + Zero Trust Access

1. Instala `cloudflared`, autentica y crea un túnel vinculado a tu subdominio (ej. `panel.example.com`).
2. Copia la plantilla [cloudflared-config.example.yml](../deploy/azure/cloudflared-config.example.yml) a `/etc/cloudflared/config.yml` y reemplaza `<TUNNEL_UUID>` y el hostname.
3. Activa el servicio `cloudflared`:
   ```bash
   sudo cloudflared service install
   sudo systemctl enable --now cloudflared
   ```
4. En **Cloudflare Zero Trust → Access**, agrega una política que permita acceso únicamente a tu identidad autorizada (doble capa junto con HTTP Basic Auth).

### Opción B (Alternativa): Caddy (HTTPS automático)

1. Apunta el registro DNS `A` de tu dominio hacia la IP pública de la VM y abre únicamente `80`/`443` en Azure NSG.
2. Instala Caddy y copia [Caddyfile.example](../deploy/azure/Caddyfile.example) a `/etc/caddy/Caddyfile` ajustando tu dominio.
3. Recarga Caddy:
   ```bash
   sudo systemctl reload caddy
   ```

---

## 7. Timers de monitoreo, respaldo y copia externa anual

1. Copia los timers de `deploy/systemd/` a `/etc/systemd/system/`, ajusta `User` y `WorkingDirectory` a `/opt/growth-suite` y actívalos:
   ```bash
   sudo cp /opt/growth-suite/deploy/systemd/meta-growth-* /etc/systemd/system/
   sudo systemctl daemon-reload
   sudo systemctl enable --now meta-growth-monitor.timer meta-growth-backup.timer
   systemctl list-timers 'meta-growth-*'
   ```
2. **Respaldo periódico fuera de Azure:** programa al menos una copia mensual (y siempre antes del vencimiento o renovación anual de Azure for Students) hacia tu equipo local o almacenamiento externo:
   ```bash
   scp "<AZURE_USER>@<VM_IP>:/opt/growth-suite/backups/*.db" ./backups_azure/
   ```
   Valida la integridad del último archivo descargado:
   ```bash
   python3 -c 'import sqlite3; c=sqlite3.connect("ultimo_backup.db"); print(c.execute("PRAGMA integrity_check;").fetchone()[0])'
   ```
