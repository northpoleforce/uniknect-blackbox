"""Offline checks: deployment arguments and certificate preflight; no SSH or service changes."""
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = next((ROOT / 'scripts').glob('deploy_*_cloud.sh'))
NAME = ROOT.name.removeprefix('uniknect-')


class CloudDeployTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.bin = self.base / 'bin'
        self.bin.mkdir()
        self.log = self.base / 'log'
        for cmd in ('python3', 'node', 'sleep'):
            self.stub(cmd, '#!/bin/bash\nexit 0\n')
        self.stub('curl', '#!/bin/bash\nprintf 200\n')
        self.stub('rsync', '#!/bin/bash\necho rsync >> "$MOCK_LOG"\n')
        self.stub('ssh', '''#!/bin/bash
args=("$@")
printf 'ssh' >> "$MOCK_LOG"
printf ' <%s>' "${args[@]}" >> "$MOCK_LOG"
printf '\\n' >> "$MOCK_LOG"
# Run only the read-only certificate preflight against a temporary filesystem.
if [[ " $* " == *" bash -s -- "* ]]; then
  input=$(cat)
  if [[ "$input" == *"证书，部署已中止"* ]]; then
    while [[ "$1" != bash ]]; do shift; done
    shift 3
    printf '%s\\n' "$input" | sed -e "s|/etc/letsencrypt/live|$MOCK_BASE/certs|g" -e "s|/etc/nginx/sites-enabled|$MOCK_BASE/sites|g" | /bin/bash -s -- "$@"
  fi
fi
''')
        self.env = dict(
            os.environ,
            PATH=str(self.bin) + ':' + os.environ['PATH'],
            MOCK_BASE=str(self.base),
            MOCK_LOG=str(self.log),
        )
        for key in (
            'BIKE_GUARD_EXTRA_BROKER',
            'BLACKBOX_EXTRA_BROKER',
            'BOTTLE_EXTRA_BROKER',
            'TTS_EXTRA_BROKER',
            'SCHEME',
        ):
            self.env.pop(key, None)

    def stub(self, name, content):
        path = self.bin / name
        path.write_text(content, encoding='utf-8')
        path.chmod(0o755)

    def run_deploy(self, extra=None, root=False):
        if NAME in ('bike-guard', 'blackbox', 'sound-bottle'):
            args = ['test-host', '203.0.113.1', 'example.test']
        elif NAME == 'sos-beacon':
            args = ['test-host', 'example.test', '/' if root else '/sos']
        else:
            args = ['test-host', 'example.test']
        if extra is not None:
            args += (['--extra-broker', extra] if NAME == 'blackbox' else [extra])
        return subprocess.run(['bash', str(SCRIPT), *args], env=self.env, text=True, capture_output=True)

    def add_cert(self):
        cert = self.base / 'certs/example.test'
        cert.mkdir(parents=True, exist_ok=True)
        (cert / 'fullchain.pem').touch()
        (cert / 'privkey.pem').touch()

    def test_missing_or_invalid_extra_broker_fails_before_remote(self):
        self.add_cert()
        for bad in (None, '', 'invalid-broker', 'http://evil.test:1883', 'bad host:1883', 'host:abc'):
            self.log.unlink(missing_ok=True)
            result = self.run_deploy(bad)
            self.assertNotEqual(result.returncode, 0, f'expected failure for extra={bad!r}')
            self.assertIn('extra-broker', result.stderr)
            self.assertFalse(self.log.exists(), f'remote command should not run for extra={bad!r}')

    def test_explicit_none_and_custom_broker(self):
        self.add_cert()
        for extra, expected in (('none', 'none'), ('private.example:1883', 'private.example:1883')):
            self.log.unlink(missing_ok=True)
            result = self.run_deploy(extra)
            self.assertEqual(result.returncode, 0, result.stderr)
            calls = self.log.read_text(encoding='utf-8')
            self.assertIn(f'<{expected}>', calls)
            self.assertNotIn('<broker.emqx.io:1883>', calls)
            self.assertIn('rsync', calls)

    def test_missing_certificate_stops_before_sync(self):
        if NAME not in ('bike-guard', 'blackbox', 'sos-beacon'):
            self.skipTest('only standalone sites generate TLS configuration')
        result = self.run_deploy(extra='none', root=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('证书', result.stderr)
        calls = self.log.read_text(encoding='utf-8') if self.log.exists() else ''
        self.assertNotIn('rsync', calls)

    def test_standalone_requires_complete_cert_pair(self):
        if NAME not in ('bike-guard', 'blackbox', 'sos-beacon'):
            self.skipTest('only standalone sites generate TLS configuration')
        self.add_cert()
        (self.base / 'certs/example.test/privkey.pem').unlink()
        result = self.run_deploy(extra='none', root=True)
        self.assertNotEqual(result.returncode, 0)
        calls = self.log.read_text(encoding='utf-8') if self.log.exists() else ''
        self.assertNotIn('rsync', calls)
        (self.base / 'certs/example.test/privkey.pem').touch()
        self.log.unlink(missing_ok=True)
        result = self.run_deploy(extra='none', root=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('rsync', self.log.read_text(encoding='utf-8'))
        source = SCRIPT.read_text(encoding='utf-8')
        self.assertIn('ssl_certificate ${CERT_DIR}/fullchain.pem;', source)
        self.assertIn('ssl_certificate_key ${CERT_DIR}/privkey.pem;', source)
        if NAME == 'blackbox':
            self.assertNotIn('rm -f /etc/nginx/sites-enabled/default', source)
        if NAME == 'sos-beacon':
            self.assertIn('listen 443 ssl;', source)

    def test_bike_guard_coexist_skips_standalone_cert_preflight(self):
        if NAME != 'bike-guard':
            self.skipTest('bike-guard coexist preflight check only')
        sites = self.base / 'sites'
        sites.mkdir(parents=True, exist_ok=True)
        (sites / 'existing.conf').write_text('include /etc/nginx/snippets/quectel-coexist-*.conf;\n', encoding='utf-8')
        result = self.run_deploy(extra='none', root=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('rsync', self.log.read_text(encoding='utf-8'))

    def test_coexist_proxy_requires_https(self):
        text = SCRIPT.read_text(encoding='utf-8')
        self.assertRegex(text, r'location \^~ [^\n]+\n    if \(\\\$scheme != https\) \{ return 403; \}')

    def test_sos_rejects_http(self):
        if NAME != 'sos-beacon':
            self.skipTest('SOS protocol option only')
        self.env['SCHEME'] = 'http'
        result = self.run_deploy(extra='none')
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(self.log.exists())


if __name__ == '__main__':
    unittest.main()
