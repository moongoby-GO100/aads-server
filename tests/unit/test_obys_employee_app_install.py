"""직원 화면(employee.html)의 '앱 설치' 버튼·안내 복구 정적 검사 (ACCT-EMPLOYEE-APP-INSTALL-BUTTON-20261130)."""
import re
from pathlib import Path

OBYS = Path(__file__).resolve().parents[2] / "app" / "static" / "apps" / "obys"
HTML = (OBYS / "employee.html").read_text(encoding="utf-8")
MODULE = (OBYS / "modules" / "pwa-install.js").read_text(encoding="utf-8")


def test_install_ids_present():
    for i in ("pwaInstallBar", "pwaInstallBtn", "pwaInstallHint"):
        assert len(re.findall(r'id="%s"' % i, HTML)) == 1, i


def test_install_bar_hidden_by_default_and_touch_target():
    assert re.search(r'id="pwaInstallBar"[^>]*\shidden', HTML)
    assert re.search(r"#pwaInstallBtn\{min-height:44px", HTML)


def test_pwa_install_module_loaded():
    assert "/static/apps/obys/modules/pwa-install.js" in HTML


def test_service_worker_registered_by_module_or_page():
    src = MODULE + HTML
    assert "/static/apps/obys/sw.js" in src and "/static/apps/obys/" in src
    assert "serviceWorker" in src


def test_module_handles_standalone_and_inapp():
    assert "display-mode: standalone" in MODULE
    assert "KAKAOTALK" in MODULE


def test_app_install_ping_kept():
    assert "/static/apps/obys/modules/app-install-ping.js" in HTML
