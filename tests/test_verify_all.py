"""Repository-verifier controls using synthetic catalogs and candidate dossiers."""
import contextlib
import gzip
from hashlib import sha256
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import verify_all  # noqa: E402


class TestCatalogDedupVerification(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        paths = patch.multiple(
            verify_all,
            CATALOG_SUMMARY=root / "catalog_summary.json",
            EXTERNAL_DISC=root / "external_discoveries.json",
            KNOWN_TICS_GZ=root / "known_tics.json.gz",
            CANDIDATES_DIR=root / "candidates",
            SCANNED_LOG=root / "scanned_targets.jsonl",
            LEADERBOARD_JSON=root / "leaderboard.json",
        )
        paths.start()
        self.addCleanup(paths.stop)
        self.tic_id = 123456789
        with gzip.open(verify_all.KNOWN_TICS_GZ, "wt", encoding="utf-8") as gz:
            json.dump({str(self.tic_id): {"tic_id": self.tic_id}}, gz)
        summary = {
            "counts": {"unique_known_tics_indexed": 1},
            "sources": {
                "known_tics_gz_sha256": sha256(verify_all.KNOWN_TICS_GZ.read_bytes()).hexdigest(),
            },
        }
        verify_all.CATALOG_SUMMARY.write_text(json.dumps(summary), encoding="utf-8")
        verify_all.EXTERNAL_DISC.write_text('{"projects": []}', encoding="utf-8")

    def _write_candidate(self, status, tic_id=None):
        tic_id = self.tic_id if tic_id is None else tic_id
        directory = verify_all.CANDIDATES_DIR / f"TIC-{tic_id}"
        directory.mkdir(parents=True)
        gates = {name: {"pass": True} for name in verify_all.REQUIRED_GATES}
        gates["gate4_leave_one_epoch_out"].update(
            min_holdout_z_sigma=4.0, mean_holdout_z_sigma=5.0,
        )
        certificate = {
            "tic_id": tic_id,
            "status": status,
            "sectors_used": [{"sector": 1}, {"sector": 2}],
            "primary_signal": {
                "gates": gates,
                "all_gates_passed": True,
                "ephemeris": dict.fromkeys(
                    ["period_d", "t0_btjd", "weighted_dip_ppm",
                     "inferred_rp_rearth", "combined_bls_snr"], 1.0,
                ),
            },
        }
        (directory / "certificate.json").write_text(json.dumps(certificate), encoding="utf-8")
        (directory / "REPORT.md").write_text("Synthetic verifier fixture\n", encoding="utf-8")
        (directory / "diagnostics.png").touch()
        return directory / "certificate.json"

    def _verify(self):
        with contextlib.redirect_stdout(io.StringIO()):
            return verify_all.verify_repository()

    def test_rejects_known_unreported_candidate_despite_passing_gate_flags(self):
        self._write_candidate("unreported_candidate")
        with self.assertRaisesRegex(AssertionError, f"TIC {self.tic_id}.*known_tics"):
            self._verify()
        self.assertFalse(verify_all.LEADERBOARD_JSON.exists())

    def test_rejects_known_pass_all_candidate_despite_passing_gate_flags(self):
        self._write_candidate("candidate_pass_all_10")
        with self.assertRaisesRegex(AssertionError, f"TIC {self.tic_id}.*known_tics"):
            self._verify()

    def test_rejects_string_tic_for_known_candidate(self):
        self._write_candidate("candidate_pass_all_10", tic_id=str(self.tic_id))
        with self.assertRaisesRegex(AssertionError, f"TIC {self.tic_id}.*known_tics"):
            self._verify()

    def test_accepts_unknown_unreported_candidate(self):
        self._write_candidate("unreported_candidate", tic_id=self.tic_id + 1)
        result = self._verify()
        self.assertEqual(result["verified_dossiers"][0]["tic_id"], self.tic_id + 1)

    def test_accepts_unknown_pass_all_candidate(self):
        self._write_candidate("candidate_pass_all_10", tic_id=self.tic_id + 1)
        result = self._verify()
        self.assertEqual(result["verified_dossiers"][0]["status"], "candidate_pass_all_10")

    def test_allows_known_reference_benchmark(self):
        self._write_candidate("reference_benchmark_ddt100")
        result = self._verify()
        self.assertEqual(result["verified_dossiers"][0]["status"], "reference_benchmark_ddt100")

    def test_allows_known_watchlist_entry(self):
        self._write_candidate("watchlist_8_plus_gates")
        result = self._verify()
        self.assertEqual(result["verified_dossiers"][0]["status"], "watchlist_8_plus_gates")

    def test_rejects_non_boolean_gate_results(self):
        path = self._write_candidate("unreported_candidate", tic_id=self.tic_id + 1)
        certificate = json.loads(path.read_text(encoding="utf-8"))
        gates = certificate["primary_signal"]["gates"]
        verify_all.LEADERBOARD_JSON.write_text("previous leaderboard\n", encoding="utf-8")
        for name in verify_all.REQUIRED_GATES:
            for value in ("false", "true", 0, 1, None, [], {}):
                with self.subTest(gate=name, value=value):
                    gates[name]["pass"] = value
                    path.write_text(json.dumps(certificate), encoding="utf-8")
                    with self.assertRaisesRegex(AssertionError, f"{name}.*boolean"):
                        self._verify()
                    self.assertEqual(
                        verify_all.LEADERBOARD_JSON.read_text(encoding="utf-8"),
                        "previous leaderboard\n",
                    )
            gates[name]["pass"] = True

    def test_rejects_non_boolean_all_gates_passed(self):
        path = self._write_candidate("watchlist_8_plus_gates")
        certificate = json.loads(path.read_text(encoding="utf-8"))
        signal = certificate["primary_signal"]
        for gate_pass in (True, False):
            signal["gates"]["gate10_rotational_modulation_guard"]["pass"] = gate_pass
            for value in ("false", "true", 0, 1, None, [], {}):
                with self.subTest(gate_pass=gate_pass, value=value):
                    signal["all_gates_passed"] = value
                    path.write_text(json.dumps(certificate), encoding="utf-8")
                    with self.assertRaisesRegex(AssertionError, "all_gates_passed.*boolean"):
                        self._verify()
                    self.assertFalse(verify_all.LEADERBOARD_JSON.exists())

    def test_false_gate_remains_a_watchlist_failure(self):
        path = self._write_candidate("watchlist_8_plus_gates")
        certificate = json.loads(path.read_text(encoding="utf-8"))
        signal = certificate["primary_signal"]
        signal["gates"]["gate10_rotational_modulation_guard"]["pass"] = False
        signal["all_gates_passed"] = False
        path.write_text(json.dumps(certificate), encoding="utf-8")
        dossier = self._verify()["verified_dossiers"][0]
        self.assertIs(dossier["all_gates_passed"], False)
        self.assertEqual(dossier["gates_passed"], 9)

    def test_boolean_summary_must_match_gate_results(self):
        path = self._write_candidate("watchlist_8_plus_gates")
        certificate = json.loads(path.read_text(encoding="utf-8"))
        certificate["primary_signal"]["all_gates_passed"] = False
        path.write_text(json.dumps(certificate), encoding="utf-8")
        with self.assertRaisesRegex(AssertionError, "all_gates_passed mismatch"):
            self._verify()


if __name__ == "__main__":
    unittest.main()
