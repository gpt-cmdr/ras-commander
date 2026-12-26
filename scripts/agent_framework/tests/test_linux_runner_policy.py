"""Linux release jobs must remain local and preserve protected PyPI publishing."""

import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]


class LinuxRunnerPolicyTests(unittest.TestCase):
    def test_no_hosted_linux_routes(self):
        for workflow in (ROOT / ".github/workflows").glob("*.yml"):
            text = workflow.read_text(encoding="utf-8")
            self.assertNotRegex(text, r"(?i)ubuntu-(latest|[0-9])", workflow.name)
            for route in re.findall(r"(?m)^    runs-on: (.+)$", text):
                self.assertTrue(
                    "self-hosted" in route
                    or route == "${{ fromJSON(matrix.self_hosted) }}"
                    or (workflow.name == "fast-hdf-macos.yml" and route == "macos-15")
                    or (workflow.name == "native-dss-macos.yml" and route == "${{ matrix.runner }}"),
                    (workflow.name, route),
                )
            for runner in re.findall(r"(?m)^\s+- runner: (.+)$", text):
                self.assertIn(runner, ("macos-15", "macos-15-intel"), workflow.name)
            for mapping in re.findall(r"(?m)^\s+self_hosted: '([^']+)'$", text):
                self.assertIn("self-hosted", mapping, workflow.name)

    def test_publish_uses_environment_token_and_approval_without_docker(self):
        text = (ROOT / ".github/workflows/publish-pypi.yml").read_text(encoding="utf-8")
        publish = text.split("\n  publish:\n", 1)[1]
        for required in (
            'runs-on: ["self-hosted", "Linux", "X64", "clb-ci-linux"]',
            "needs: validate",
            "name: pypi",
            "vars.PUBLISH_PYPI == 'true'",
            "TWINE_USERNAME: __token__",
            "python -m twine upload --non-interactive --config-file /dev/null dist/*",
        ):
            self.assertIn(required, publish)
        self.assertNotIn("pypa/gh-action-pypi-publish", publish)
        self.assertNotIn("actions/checkout", publish)
        # PyPI accepts attestations only with trusted publishing.
        self.assertNotIn("id-token", text)
        self.assertNotIn("--attestations", text)
        self.assertNotIn("pypi_attestations", text)

    def test_only_the_upload_step_can_read_the_token(self):
        text = (ROOT / ".github/workflows/publish-pypi.yml").read_text(encoding="utf-8")
        self.assertEqual(text.count("secrets."), 1)
        before, upload = text.split("- name: Publish to PyPI with the API token\n", 1)
        self.assertNotIn("secrets.", before)
        self.assertIn("TWINE_PASSWORD: ${{ secrets.PYPI_API_TOKEN }}", upload)
        # The last step: nothing after it inherits or prints the token.
        self.assertNotIn("- name:", upload)
        script = upload.split("run: |\n", 1)[1]
        self.assertLess(script.index('[ -z "$TWINE_PASSWORD" ]'), script.index("twine upload"))
        self.assertIn("::error::PYPI_API_TOKEN is empty", script)
        self.assertEqual(script.count("TWINE_PASSWORD"), 1)

    def test_publish_clears_stale_artifacts_before_download(self):
        text = (ROOT / ".github/workflows/publish-pypi.yml").read_text(encoding="utf-8")
        publish = text.split("\n  publish:\n", 1)[1]
        cleanup = publish.index("name: Clear the publish artifact directory")
        download = publish.index("name: Download the validated distributions")
        self.assertLess(cleanup, download)
        self.assertIn("rm -rf -- dist", publish[cleanup:download])
        # No interpreter is guaranteed before setup-python runs.
        self.assertNotIn("python", publish[cleanup:download].split("run:", 1)[1])
        self.assertLess(cleanup, publish.index("uses: actions/setup-python"))
