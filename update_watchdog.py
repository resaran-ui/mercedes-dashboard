"""
QNAP'taki watchdog.sh dosyasını günceller:
- 'mercedes' containerını for döngüsüne ekler
- Cloudflare tunnel bloğunu ekler

Çalıştır: python update_watchdog.py
"""

import getpass
import os
import sys
import paramiko

HOST = os.environ.get("QNAP_HOST", "YOUR_QNAP_IP")
USER = os.environ.get("QNAP_USER", "your_qnap_user")
WATCHDOG = "/share/CACHEDEV1_DATA/Web/watchdog.sh"

# Cloudflare Tunnel token — set via CLOUDFLARE_TUNNEL_TOKEN env var
# Get it from: Cloudflare Zero Trust → Networks → Tunnels → your tunnel → Configure
REAL_TOKEN = os.environ.get("CLOUDFLARE_TUNNEL_TOKEN", "")


def run(ssh, cmd):
    print(f"$ {cmd}")
    _, out, err = ssh.exec_command(cmd)
    stdout = out.read().decode()
    stderr = err.read().decode()
    if stdout:
        print(stdout, end="")
    if stderr:
        print(stderr, end="", file=sys.stderr)
    return stdout


def main():
    pw = getpass.getpass(f"SSH şifresi ({USER}@{HOST}): ")

    ssh = paramiko.SSHClient()
    ssh.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    ssh.connect(HOST, username=USER, password=pw, timeout=15)
    print(f"✅ SSH bağlandı → {HOST}")

    # watchdog.sh oku
    content = run(ssh, f"cat {WATCHDOG}").strip()
    if not content:
        print("❌ watchdog.sh bulunamadı veya boş")
        ssh.close()
        return

    print(f"\n--- Mevcut watchdog.sh ({len(content)} karakter) ---")

    # mercedes zaten var mı?
    if "mercedes" in content:
        print("ℹ️  'mercedes' zaten watchdog.sh içinde — atlanıyor")
    else:
        # For döngüsüne mercedes ekle
        # Pattern: for NAME in ... — tüm container isimlerini bul ve sona ekle
        import re

        # "for X in a b c" veya "for X in\n  a b c" tarzı döngü
        # Basit yaklaşım: son container isminden sonra mercedes ekle
        new_content = re.sub(
            r'(for\s+\w+\s+in\s+)([\w\s]+)',
            lambda m: m.group(0).rstrip() + " mercedes",
            content,
            count=1
        )
        if new_content == content:
            print("⚠️  For döngüsü bulunamadı — sona manuel ekle")
        else:
            content = new_content
            print("✅ 'mercedes' for döngüsüne eklendi")

    # Mercedes tunnel bloğu zaten var mı?
    if "mercedes" in content and "cloudflared" in content and "mercedes" in content:
        # Daha spesifik kontrol
        if f"# mercedes tunnel" in content or "mercedes-tunnel" in content:
            print("ℹ️  Mercedes tunnel bloğu zaten var")
        else:
            # Tunnel bloğu ekle
            mercedes_block = f"""
# mercedes tunnel
MERCEDES_TUNNEL_PID=""
start_mercedes_tunnel() {{
  docker run -d --rm --name mercedes-tunnel \\
    cloudflare/cloudflared:latest \\
    tunnel --no-autoupdate run \\
    --token {REAL_TOKEN} \\
    > /dev/null 2>&1
  MERCEDES_TUNNEL_PID=$(docker inspect -f '{{{{.State.Pid}}}}' mercedes-tunnel 2>/dev/null)
}}
stop_mercedes_tunnel() {{
  docker stop mercedes-tunnel 2>/dev/null || true
}}
"""
            content = content + "\n" + mercedes_block
            print("✅ Mercedes tunnel bloğu eklendi")
    else:
        # Tunnel bloğu ekle
        mercedes_block = f"""
# mercedes tunnel
start_mercedes_tunnel() {{
  docker stop mercedes-tunnel 2>/dev/null || true
  docker run -d --rm --name mercedes-tunnel \\
    cloudflare/cloudflared:latest \\
    tunnel --no-autoupdate run \\
    --token {REAL_TOKEN}
}}
"""
        content = content + "\n" + mercedes_block
        print("✅ Mercedes tunnel bloğu eklendi")

    # Yeni içeriği yaz
    sftp = ssh.open_sftp()
    with sftp.open(WATCHDOG, 'w') as f:
        f.write(content)
    sftp.close()
    print(f"✅ {WATCHDOG} güncellendi")

    # Mevcut watchdog.sh içeriğini göster
    print("\n--- Güncellenmiş watchdog.sh ---")
    run(ssh, f"cat {WATCHDOG}")

    ssh.close()
    print("\n✅ Bitti!")


if __name__ == "__main__":
    main()
