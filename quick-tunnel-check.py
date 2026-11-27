"""Serve a temporary test page for manually checking a Cloudflare Quick Tunnel."""

import argparse
import concurrent.futures
import http.server
import re
import secrets
import subprocess
import time
import urllib.request
from pathlib import Path


PAGE = """<!doctype html>
<html lang="ru">
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Проверка Cloudflare Quick Tunnel</title>
<style>
  body { font: 17px/1.55 system-ui, sans-serif; margin: 0; background: #f5f6f8; color: #18202b; }
  main { max-width: 35rem; margin: 9vh auto; padding: 0 1.25rem; }
  h1 { font-size: clamp(1.6rem, 6vw, 2.25rem); line-height: 1.15; }
  .checks { background: white; border: 1px solid #dce1e8; border-radius: 12px; padding: 1rem; }
  p { margin: 0 0 .75rem; }
  button { font: inherit; padding: .45rem .8rem; border: 1px solid #2256a0; border-radius: 6px;
           color: #fff; background: #2256a0; cursor: pointer; }
</style>
<main>
  <h1>Проверка Cloudflare Quick Tunnel</h1>
  <p>Для проверки оператора отключи Wi-Fi и VPN, оставь мобильные данные и открой эту ссылку.</p>
  <section class="checks">
    <p><strong>Страница открылась.</strong></p>
    <p id="result" role="status">Проверяем загрузку файла на 64 КБ…</p>
    <button id="retry" type="button">Повторить загрузку</button>
    <noscript><p>Для проверки файла в браузере нужен JavaScript.</p></noscript>
  </section>
</main>
<script>
  const result = document.querySelector('#result');
  const button = document.querySelector('#retry');
  async function check() {
    button.disabled = true;
    result.textContent = 'Проверяем загрузку файла на 64 КБ…';
    const controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(), 12000);
    const start = performance.now();
    try {
      const response = await fetch('/test.bin?' + Date.now(), {
        cache: 'no-store', signal: controller.signal
      });
      if (!response.ok) throw new Error('HTTP ' + response.status);
      const file = new Uint8Array(await response.arrayBuffer());
      const end = new TextDecoder().decode(file.slice(-14));
      if (file.length !== 65536 || end !== 'QUICK_TEST_END') {
        throw new Error('файл пришёл не целиком');
      }
      const seconds = ((performance.now() - start) / 1000).toFixed(1);
      result.textContent = 'Файл 64 КБ загрузился целиком за ' + seconds + ' с.';
    } catch (error) {
      const reason = error.name === 'AbortError' ? 'истекло 12 секунд' : error.message;
      result.textContent = 'Файл не загрузился целиком (' + reason + ').';
    } finally {
      clearTimeout(timeout);
      button.disabled = false;
    }
  }
  button.addEventListener('click', check);
  check();
</script>
</html>""".encode("utf-8")

FILE_END = b"QUICK_TEST_END"
TEST_FILE = secrets.token_bytes(65536 - len(FILE_END)) + FILE_END


class TestHandler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        path = self.path.split("?", 1)[0]
        if path == "/":
            content, media_type = PAGE, "text/html; charset=utf-8"
        elif path == "/test.bin":
            content, media_type = TEST_FILE, "application/octet-stream"
        else:
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header("Content-Type", media_type)
        self.send_header("Content-Length", str(len(content)))
        self.send_header("Cache-Control", "no-store, no-transform")
        self.end_headers()
        self.wfile.write(content)

    def log_message(self, *_args):
        pass


def verify_public_url(url):
    for path, expected in (("/", PAGE), ("/test.bin", TEST_FILE)):
        try:
            with urllib.request.urlopen(url + path, timeout=4) as response:
                if response.status != 200 or response.read() != expected:
                    return False
        except OSError:
            return False
    return True


def run(args):
    deadline = time.monotonic() + args.minutes * 60
    args.run_directory.mkdir(parents=True)
    log_path = args.run_directory / "cloudflared.log"
    link_path = args.run_directory / "url.txt"
    with (
        http.server.ThreadingHTTPServer(("127.0.0.1", 0), TestHandler) as server,
        concurrent.futures.ThreadPoolExecutor(max_workers=1) as checker,
    ):
        server.timeout = 0.5
        origin = f"http://127.0.0.1:{server.server_port}"
        with log_path.open("wb") as log:
            process = subprocess.Popen(
                [str(args.cloudflared), "tunnel", "--url", origin],
                stdout=log,
                stderr=log,
            )
            try:
                readiness_deadline = time.monotonic() + 45
                url = None
                verification = None
                first_success = None
                while time.monotonic() < deadline and process.poll() is None:
                    server.handle_request()
                    if link_path.is_file():
                        continue
                    if time.monotonic() >= readiness_deadline:
                        raise RuntimeError(f"Public HTTPS check failed. See {log_path}")
                    if url is None:
                        match = re.search(
                            r"https://[a-z0-9-]+\.trycloudflare\.com",
                            log_path.read_text(encoding="utf-8", errors="replace"),
                        )
                        if match is None:
                            continue
                        url = match[0]
                    if verification is None:
                        verification = checker.submit(verify_public_url, url)
                    elif verification.done():
                        if not verification.result():
                            first_success = None
                        elif first_success is None:
                            first_success = time.monotonic()
                        elif time.monotonic() - first_success >= 8:
                            link_path.write_text(url, encoding="utf-8")
                            print(url, flush=True)
                        verification = None
            finally:
                if process.poll() is None:
                    process.terminate()
                    process.wait(timeout=5)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("cloudflared", type=Path)
    parser.add_argument("run_directory", type=Path)
    parser.add_argument("--minutes", type=int, default=30)
    run(parser.parse_args())
