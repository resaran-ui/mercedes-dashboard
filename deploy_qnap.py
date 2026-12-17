"""
QNAP'a mercedes-dashboard deploy eder.
Sistem ssh/tar kullanır — paramiko gerekmez.
Çalıştır: python deploy_qnap.py
"""

import os
import sys
import pathlib
import subprocess

HOST = os.environ.get("QNAP_HOST", "YOUR_QNAP_IP")
USER = os.environ.get("QNAP_USER", "your_qnap_user")
REMOTE_DIR = "/share/CACHEDEV1_DATA/data/Web/mercedes"
DOCKER = "/share/CACHEDEV1_DATA/.qpkg/container-station/usr/bin/.libs/docker"
DOCKER_ENV = "DOCKER_HOST=unix:///var/run/system-docker.sock"

LOCAL = pathlib.Path(__file__).parent
SSH_HOST = f"{USER}@{HOST}"


def ssh(cmd: str) -> int:
    print(f"\n$ {cmd}")
    result = subprocess.run(["ssh", SSH_HOST, cmd])
    return result.returncode


def main():
    print(f"🔗 {SSH_HOST} → {REMOTE_DIR}")

    # Hedef dizini oluştur (tokens alt dizini de dahil — volume mount)
    if ssh(f"mkdir -p {REMOTE_DIR}/tokens") != 0:
        print("❌ Dizin oluşturulamadı — SSH bağlantısını kontrol et")
        sys.exit(1)
    print("✅ Uzak dizin hazır")

    # Dosyaları tar ile aktar (tokens, cache, git hariç)
    print("\n📤 Dosyalar yükleniyor...")
    excludes = [
        "--exclude=./tokens",
        "--exclude=./__pycache__",
        "--exclude=./.git",
        "--exclude=./deploy_qnap.py",
        "--exclude=./explore_api.py",
        "--exclude=*.pyc",
        "--exclude=*.pyo",
        "--exclude=*.egg-info",
    ]
    tar_cmd  = ["tar", "czf", "-"] + excludes + ["."]
    ssh_cmd  = ["ssh", SSH_HOST, f"cd {REMOTE_DIR} && tar xzf -"]

    tar_proc = subprocess.Popen(tar_cmd, stdout=subprocess.PIPE, cwd=str(LOCAL))
    ssh_proc = subprocess.Popen(ssh_cmd, stdin=tar_proc.stdout)
    tar_proc.stdout.close()
    ssh_rc  = ssh_proc.wait()
    tar_rc  = tar_proc.wait()

    if tar_rc != 0 or ssh_rc != 0:
        print(f"❌ Yükleme başarısız (tar={tar_rc}, ssh={ssh_rc})")
        sys.exit(1)
    print("✅ Dosyalar yüklendi")

    # Docker: rebuild + başlat (compose down YOK — QNAP dnsmasq NAT hatası verir)
    build_cmd = (
        f"cd {REMOTE_DIR} && "
        f"{DOCKER_ENV} {DOCKER} compose up -d --build --force-recreate"
    )
    rc = ssh(build_cmd)
    if rc != 0:
        print(f"⚠️  Build tamamlandı (çıkış kodu: {rc})")
    else:
        print("\n✅ Container başlatıldı")

    # Durum
    ssh(f"{DOCKER_ENV} {DOCKER} ps --filter name=mercedes "
        f"--format 'table {{{{.Names}}}}\t{{{{.Status}}}}'")
    ssh("curl -s -o /dev/null -w '%{http_code}' http://localhost:8000/ "
        "|| echo 'henüz cevap vermiyor'")

    print("\n🎉 Deploy tamamlandı!")


if __name__ == "__main__":
    main()
