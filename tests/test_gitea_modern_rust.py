"""The dispatch-only Rust workflow keeps the pilot checkout and cache invariants."""
from pathlib import Path
import unittest


WORKFLOW = Path(__file__).resolve().parents[1] / ".gitea/workflows/modern-rust.yaml"


class ModernRustWorkflowTests(unittest.TestCase):
    def setUp(self):
        self.text = WORKFLOW.read_text(encoding="utf-8")

    def test_dispatch_only_and_does_not_touch_required_pr_contexts(self):
        self.assertIn("workflow_dispatch:", self.text)
        self.assertNotIn("pull_request:", self.text)
        self.assertNotIn("schedule:", self.text)
        self.assertIn("runs-on: ori-linux-x64", self.text)
        self.assertIn("cancel-in-progress: true", self.text)

    def test_checkout_pins_repository_revision_and_hides_the_job_token(self):
        for invariant in (
            '[[ "$REPO" == evgeny/openradioinspector-migration-pilot ]]',
            '[[ "$SOURCE" =~ ^[0-9a-f]{40}$ ]]',
            'test "$(uname -sm)" = \'Linux x86_64\'',
            '--depth=1',
            'unset JOB_TOKEN GIT_CONFIG_VALUE_0 GIT_CONFIG_COUNT',
            'test "$(git -C "$work/repository" rev-parse HEAD)" = "$SOURCE"',
            'http.followRedirects',
        ):
            self.assertIn(invariant, self.text)

    def test_cache_is_runner_owned_and_gates_use_the_locked_workspace(self):
        for invariant in (
            'group: modern-rust-${{ github.event.inputs.source_sha || github.ref }}',
            'mkdir -m 700 -p "$cache"',
            'test "$(stat -c %u "$cache")" = "$(id -u)"',
            'env.setdefault("RUSTUP_HOME", str(scratch / "rustup-home"))',
            'env.setdefault("CARGO_HOME", str(scratch / "cargo-home"))',
            'pilot_toolchain.prepare("linux-amd64", scratch, env)',
            '"component", "add", "--toolchain"',
            'cargo fetch --locked',
            'cargo fmt --all -- --check',
            'cargo clippy --workspace --all-features --all-targets --locked',
            'cargo test --workspace --all-features --locked',
            '-D warnings',
        ):
            self.assertIn(invariant, self.text)


    def test_alsa_preflight_fails_fast_with_provisioning_guidance(self):
        for invariant in (
            'command -v pkg-config >/dev/null 2>&1 || ! pkg-config --exists alsa',
            'libasound2-dev (alsa.pc) for alsa-sys',
            'docs/rust-audio.md',
        ):
            self.assertIn(invariant, self.text)
        self.assertLess(self.text.index('pkg-config --exists alsa'),
                        self.text.index('pilot_toolchain.prepare'))


if __name__ == "__main__":
    unittest.main()
