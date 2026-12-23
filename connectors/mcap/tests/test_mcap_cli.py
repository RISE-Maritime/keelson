"""Tests for MCAP connector CLI."""


class TestMcapRecordCli:
    """Tests for mcap-record (keelson2mcap.py) CLI."""

    def test_help_output(self, run_connector):
        """Test that --help works and returns expected output."""
        result = run_connector("mcap", "mcap-record", ["--help"])
        assert result.returncode == 0
        assert "keelson2mcap" in result.stdout
        assert "--output-folder" in result.stdout
        assert "--key" in result.stdout
        assert "--exclude-key" in result.stdout
        assert "--warn-if-silent-s" in result.stdout

    def test_requires_key_argument(self, run_connector):
        """Test that -k/--key is required."""
        result = run_connector("mcap", "mcap-record", ["--output-folder", "/tmp"])
        assert result.returncode != 0
        assert "required" in result.stderr.lower() or "key" in result.stderr.lower()

    def test_invalid_exclusion_fails_before_recording(self, run_connector, temp_dir):
        result = run_connector(
            "mcap",
            "mcap-record",
            [
                "-k",
                "rise/@v0/**",
                "-x",
                "invalid//key",
                "--output-folder",
                str(temp_dir),
            ],
        )
        assert result.returncode == 2
        assert "invalid Zenoh key expression" in result.stderr
        assert "invalid//key" in result.stderr
        assert not list(temp_dir.glob("*.mcap"))

    def test_requires_output_folder(self, run_connector):
        """Test that --output-folder is required."""
        result = run_connector("mcap", "mcap-record", ["--key", "test/**"])
        assert result.returncode != 0
        assert "required" in result.stderr.lower() or "output" in result.stderr.lower()

    def test_mode_choices(self, run_connector):
        """Test that --mode only accepts peer or client."""
        result = run_connector(
            "mcap",
            "mcap-record",
            ["--key", "test/**", "--output-folder", "/tmp", "--mode", "invalid"],
        )
        assert result.returncode != 0
        assert "invalid" in result.stderr.lower() or "choice" in result.stderr.lower()

    def test_rotate_when_choices(self, run_connector):
        """Test that --rotate-when accepts valid choices."""
        result = run_connector("mcap", "mcap-record", ["--help"])
        assert "--rotate-when" in result.stdout
        # Check that valid choices are documented
        assert "H" in result.stdout  # hourly
        assert "D" in result.stdout  # daily


class TestMcapReplayCli:
    """Tests for mcap-replay (mcap2keelson.py) CLI."""

    def test_help_output(self, run_connector):
        """Test that --help works and returns expected output."""
        result = run_connector("mcap", "mcap-replay", ["--help"])
        assert result.returncode == 0
        assert "mcap2keelson" in result.stdout
        assert "--mcap-file" in result.stdout
        assert "--realm" in result.stdout
        assert "--entity-id" in result.stdout
        assert "--source-id" in result.stdout
        assert "--base-directory" in result.stdout
        assert "--entity-prefix" in result.stdout
        assert "--replay-key-tag" not in result.stdout

    def test_entity_prefix_defaults_to_rec(self, run_connector):
        """Replayed keys are republished under rec-<entity> unless told otherwise."""
        result = run_connector("mcap", "mcap-replay", ["--help"])
        assert result.returncode == 0
        assert "default: rec-" in result.stdout

    def test_realm_entity_source_have_defaults(self, run_connector):
        """--realm/--entity-id/--source-id default to rise/keelson/0 in --help output."""
        result = run_connector("mcap", "mcap-replay", ["--help"])
        assert result.returncode == 0
        assert "default: rise" in result.stdout
        assert "default: keelson" in result.stdout
        assert "default: 0" in result.stdout

    def test_base_directory_auto_derives_from_mcap_file(self, run_connector):
        """--help documents that --base-directory defaults to --mcap-file's parent."""
        result = run_connector("mcap", "mcap-replay", ["--help"])
        assert result.returncode == 0
        assert "parent of --mcap-file" in result.stdout


class TestMcapTaggCli:
    """Tests for mcap-tagg CLI."""

    def test_help_output(self, run_connector):
        """Test that --help works and returns expected output."""
        result = run_connector("mcap", "mcap-tagg", ["--help"])
        assert result.returncode == 0
        assert "mcap-tagg" in result.stdout
        assert "--input-dir" in result.stdout

    def test_requires_input_dir(self, run_connector):
        """Test that --input-dir is required."""
        result = run_connector("mcap", "mcap-tagg", [])
        assert result.returncode != 0
        assert "required" in result.stderr.lower() or "input" in result.stderr.lower()
