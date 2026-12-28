"""Linux jobs must use free standard runners and preserve protected PyPI publishing."""

import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]


class LinuxRunnerPolicyTests(unittest.TestCase):
    def test_policy_allows_hosted_runners_only_for_public_repositories(self):
        text = (ROOT / "AGENTS.md").read_text(encoding="utf-8")
        policy = text.split("## GitHub Actions runner policy", 1)[1].split("\n## ", 1)[0]
        policy = " ".join(policy.split())
        for required in (
            "The change applies to public repositories only.",
            "In a private repository, every Linux and Windows job stays on CLB self-hosted runners.",
            "Never use larger GitHub-hosted runners.",
            "Keep hosted macOS qualification manual and approval-gated.",
        ):
            self.assertIn(required, policy)

    def test_only_free_standard_hosted_routes(self):
        standard = ("ubuntu-latest", "ubuntu-24.04", "windows-latest")
        macos = {"fast-hdf-macos.yml", "native-dss-macos.yml"}
        for workflow in (ROOT / ".github/workflows").glob("*.yml"):
            text = workflow.read_text(encoding="utf-8")
            allowed = ("macos-15", "macos-15-intel") if workflow.name in macos else standard
            routes = re.findall(r"(?m)^    runs-on: (.+)$", text)
            self.assertTrue(routes, workflow.name)
            for route in routes:
                self.assertTrue(
                    route in allowed or route == "${{ matrix.runner }}" or "self-hosted" in route,
                    (workflow.name, route),
                )
            for runner in re.findall(r"(?m)^\s+(?:- )?runner: (.+)$", text):
                self.assertIn(runner, allowed, workflow.name)

    def test_publish_uses_environment_token_and_approval_without_docker(self):
        text = (ROOT / ".github/workflows/publish-pypi.yml").read_text(encoding="utf-8")
        publish = text.split("\n  publish:\n", 1)[1]
        for required in (
            "runs-on: ubuntu-latest",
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
