"""Pruebas de integridad para los artefactos de despliegue Fase 5 (Oracle Cloud ARM64)."""

from __future__ import annotations

import subprocess
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent


def test_setup_oracle_script_syntax_and_contents() -> None:
    script = ROOT_DIR / "deploy" / "setup_oracle.sh"
    assert script.is_file()

    proc = subprocess.run(
        ["bash", "-n", str(script)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr

    content = script.read_text(encoding="utf-8")
    for expected in ("python3", "python3-venv", "ffmpeg", "sqlite3", "chmod 600", "backups", "data"):
        assert expected in content


def test_systemd_units_and_operations_doc_present() -> None:
    systemd_dir = ROOT_DIR / "deploy" / "systemd"
    monitor_svc = systemd_dir / "meta-growth-monitor.service"
    monitor_tmr = systemd_dir / "meta-growth-monitor.timer"
    backup_svc = systemd_dir / "meta-growth-backup.service"
    backup_tmr = systemd_dir / "meta-growth-backup.timer"
    ops_doc = ROOT_DIR / "docs" / "OPERATIONS.md"

    for path in (monitor_svc, monitor_tmr, backup_svc, backup_tmr, ops_doc):
        assert path.is_file(), f"Falta archivo esperado: {path}"

    assert "cli monitor --json-output" in monitor_svc.read_text(encoding="utf-8")
    assert "OnCalendar=00/6:00:00" in monitor_tmr.read_text(encoding="utf-8")
    backup_text = backup_svc.read_text(encoding="utf-8")
    assert ".backup" in backup_text
    assert "-mtime +14 -delete" in backup_text
    assert "%%Y%%m%%d_%%H%%M%%S" in backup_text
    assert "Unit=meta-growth-backup.service" in backup_tmr.read_text(encoding="utf-8")
