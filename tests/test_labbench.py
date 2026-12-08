from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from labbench.errors import AuthorizationDenied, BindingMismatch, InvalidStateError
from labbench.lab import Lab
from labbench.scenarios import (
    issue_correct_bundle,
    issue_presence_only,
    run_core_scenario,
    run_holder_loss_demo,
    run_release_package_scenario,
)
from labbench.store import new_id
from labbench.release import (
    DETAIL_COARSE,
    DETAIL_PRECISE,
    USAGE_PENDING,
    USAGE_PRESERVE,
    USAGE_RETEACH,
    assert_practice_package,
    classify_usage,
    find_forbidden,
)


class UsageClassificationTests(unittest.TestCase):
    def test_settled_step_is_reteachable(self) -> None:
        cert = {"available_details": [DETAIL_COARSE, DETAIL_PRECISE], "usage_override": None}
        self.assertEqual(classify_usage(cert, lambda _c: "settled"), USAGE_RETEACH)

    def test_unsettled_or_unknown_step_is_still_pending(self) -> None:
        cert = {"available_details": [DETAIL_COARSE], "usage_override": None}
        for state in ("pending", "active", "unknown"):
            self.assertEqual(
                classify_usage(cert, lambda _c, s=state: s), USAGE_PENDING,
                "未结清/未知的片段必须 fail-closed 为待领",
            )

    def test_segment_without_reusable_detail_is_preserve_trace(self) -> None:
        cert = {"available_details": [], "usage_override": None}
        self.assertEqual(classify_usage(cert, lambda _c: "settled"), USAGE_PRESERVE)

    def test_explicit_override_wins(self) -> None:
        cert = {"available_details": [DETAIL_PRECISE], "usage_override": USAGE_PENDING}
        self.assertEqual(classify_usage(cert, lambda _c: "settled"), USAGE_PENDING)


class ReleasePackageTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.result = run_release_package_scenario(Path(self._td.name) / "release")

    def tearDown(self) -> None:
        self._td.cleanup()

    def test_all_settled_steps_are_reteachable(self) -> None:
        self.result["authority"].state_resolver  # bound resolver
        for cert in self.result["segments"]:
            self.assertEqual(
                classify_usage(cert, self.result["authority"].state_resolver), USAGE_RETEACH
            )

    def test_packages_are_practice_not_completion_and_leak_nothing(self) -> None:
        for pkg in (self.result["pkg_a"], self.result["pkg_b"]):
            assert_practice_package(pkg)
            self.assertEqual(find_forbidden(pkg, self.result["forbidden"]), [])

    def test_positions_registered_as_completion_are_rejected(self) -> None:
        fake = dict(self.result["pkg_a"])
        fake.pop("artifact_kind", None)
        fake["card_id"] = "card_x"
        with self.assertRaises(Exception):
            assert_practice_package(fake)

    def test_school_a_gets_coarse_and_school_b_gets_precise(self) -> None:
        self.assertTrue(all(s["detail"] == DETAIL_COARSE for s in self.result["pkg_a"]["segments"]))
        self.assertTrue(all(s["detail"] == DETAIL_PRECISE for s in self.result["pkg_b"]["segments"]))

    def test_pending_change_removes_segment_from_real_download_and_refetch(self) -> None:
        pending = self.result["download_a_reduced"]["segments"]
        refetched = self.result["refetch_b_reduced"]["segments"]
        self.assertEqual(len(pending), 3)
        self.assertEqual(len(refetched), 3)
        target_alias = self.result["segments"][1]["release_alias"]
        self.assertNotIn(target_alias, [s["release_segment"] for s in pending])
        self.assertNotIn(target_alias, [s["release_segment"] for s in refetched])

    def test_narrowed_recipient_permission_removes_precise_from_real_download(self) -> None:
        narrowed = self.result["download_b_narrow"]["segments"]
        self.assertTrue(all(s["detail"] == DETAIL_COARSE for s in narrowed))
        self.assertNotEqual(len(narrowed), len(self.result["pkg_b"]["segments"]),
                            "收窄许可应当真正改变交付内容")

    def test_expired_precise_license_falls_back_to_coarse(self) -> None:
        self.assertTrue(
            all(s["detail"] == DETAIL_COARSE for s in self.result["expired_download"]["segments"])
        )

    def test_issued_b_cache_stays_verifiable(self) -> None:
        report = self.result["authority"].verify_issued(self.result["pkg_b"])
        self.assertTrue(report["ok"])


class CoreScenarioTests(unittest.TestCase):
    def test_holder_mode_full_security_scenario(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            result = run_core_scenario(Path(td) / "holder", mode="holder")
            self.assertEqual(result["mode"], "holder")
            lab: Lab = result["lab"]
            state_b = lab.bench_b.read_state()
            self.assertEqual(state_b["seats"][result["seat_b_id"]]["status"], "closed")
            self.assertTrue(Path(result["lab"].root / "exports/school_a_export.json").exists())

    def test_registry_mode_full_security_scenario(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            result = run_core_scenario(Path(td) / "registry", mode="registry")
            lab: Lab = result["lab"]
            link = lab.registry.find_by_account("school_a", "A-1001")
            self.assertIsNotNone(link)
            self.assertIn("school_b", link["school_accounts"])
            self.assertTrue(link.get("corrections"))

    def test_holder_loss_cannot_recover_link_but_can_rebind(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            result = run_holder_loss_demo(Path(td) / "loss")
            self.assertTrue(Path(result["lab"].root / "exports/school_a_export.json").exists())


class IsolatedSecurityPropertyTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.root = Path(self._td.name)
        self.lab = Lab.create(self.root / "lab", mode="holder")
        self.cast = self.lab.seed_named_cast()
        self.ids = [self.cast["a_card"]["card_id"], self.cast["b_card"]["card_id"]]

    def tearDown(self) -> None:
        self._td.cleanup()

    def test_same_name_does_not_authorize_mixed_cards(self) -> None:
        mixed = [self.cast["a_card"]["card_id"], self.cast["classmate_b_card"]["card_id"]]
        self.assertEqual(self.lab.resolve_card(mixed[0])["status"], "active")
        self.assertEqual(self.lab.resolve_card(mixed[1])["status"], "active")
        self.assertEqual(
            self.lab.resolve_card(mixed[0])["name"],
            self.lab.resolve_card(mixed[1])["name"],
        )

        with self.assertRaises(BindingMismatch):
            self.cast["protagonist"].issue_bundle(
                mixed,
                bench_id="bench_a",
                nonce=self.lab.bench_a.create_challenge("open"),
                oracle=self.lab.oracle,
            )

        nonce = self.lab.bench_a.create_challenge("open")
        pid = new_id("attack")
        bundle = {
            "mode": "holder",
            "nonce": nonce,
            "card_ids": sorted(mixed),
            "same_proof": {"proof_id": new_id("fake"), "presentation_id": pid},
            "presence_proof": issue_presence_only(
                self.lab, self.cast, bench_id="bench_a", nonce=nonce, presentation_id=pid
            ),
        }
        with self.assertRaises(AuthorizationDenied):
            self.lab.bench_a.open_seat(
                bundle,
                resolve_card=self.lab.resolve_card,
                verify_identity=self.lab.verify_identity,
                receipt_book=self.lab.receipt_book,
            )
        self.assertEqual(len(self.lab.bench_a.read_state()["seats"]), 0)

    def test_proof_is_audience_and_nonce_bound(self) -> None:
        nonce_a = self.lab.bench_a.create_challenge("presence")
        pid = new_id("p")
        proof = self.cast["protagonist"].issue_presence_proof(
            bench_id="bench_a",
            nonce=nonce_a,
            oracle=self.lab.oracle,
            presentation_id=pid,
        )
        nonce_b = self.lab.bench_b.create_challenge("presence")
        claims = {"presentation_id": pid}
        self.assertFalse(
            self.lab.oracle.verify_one(
                proof,
                proof_type="presence",
                bench_id="bench_b",
                nonce=nonce_b,
                claims=claims,
            )
        )
        self.assertTrue(
            self.lab.oracle.verify_one(
                proof,
                proof_type="presence",
                bench_id="bench_a",
                nonce=nonce_a,
                claims=claims,
            )
        )
        # One-time use: second verification fails.
        self.assertFalse(
            self.lab.oracle.verify_one(
                proof,
                proof_type="presence",
                bench_id="bench_a",
                nonce=nonce_a,
                claims=claims,
            )
        )

    def test_handoff_requires_new_presence_and_rejects_replay(self) -> None:
        nonce_a = self.lab.bench_a.create_challenge("open")
        bundle_a = issue_correct_bundle(self.lab, self.cast, self.ids, "bench_a", nonce_a)
        seat_a, token_a = self.lab.bench_a.open_seat(
            bundle_a,
            resolve_card=self.lab.resolve_card,
            verify_identity=self.lab.verify_identity,
            receipt_book=self.lab.receipt_book,
        )
        self.lab.bench_a.start_operation(token_a)
        self.lab.bench_a.operate_next(token_a)
        self.lab.bench_a.interrupt_operation(token_a)
        code, receipt = self.lab.bench_a.create_handoff_receipt(token_a, "bench_b")

        nonce_b = self.lab.bench_b.create_challenge("handoff")
        bundle_b = issue_correct_bundle(self.lab, self.cast, self.ids, "bench_b", nonce_b)
        missing = json.loads(json.dumps(bundle_b))
        missing["presence_proof"] = {
            "proof_id": new_id("missing"),
            "presentation_id": bundle_b["same_proof"]["presentation_id"],
        }
        with self.assertRaises(AuthorizationDenied):
            self.lab.bench_b.accept_handoff(
                code,
                missing,
                old_bench=self.lab.bench_a,
                resolve_card=self.lab.resolve_card,
                verify_identity=self.lab.verify_identity,
                receipt_book=self.lab.receipt_book,
            )

        seat_b, token_b = self.lab.bench_b.accept_handoff(
            code,
            bundle_b,
            old_bench=self.lab.bench_a,
            resolve_card=self.lab.resolve_card,
            verify_identity=self.lab.verify_identity,
            receipt_book=self.lab.receipt_book,
        )
        self.assertEqual(seat_b["operation"]["sample"]["next_step"], 1)
        self.assertEqual(
            self.lab.bench_a.read_state()["handoff_receipts"][receipt["receipt_id"]]["status"],
            "accepted",
        )

        replay_nonce = self.lab.bench_b.create_challenge("handoff")
        replay_bundle = issue_correct_bundle(self.lab, self.cast, self.ids, "bench_b", replay_nonce)
        with self.assertRaises(AuthorizationDenied):
            self.lab.bench_b.accept_handoff(
                code,
                replay_bundle,
                old_bench=self.lab.bench_a,
                resolve_card=self.lab.resolve_card,
                verify_identity=self.lab.verify_identity,
                receipt_book=self.lab.receipt_book,
            )

        self.lab.bench_b.resume_operation(token_b)
        completed = False
        for _ in range(4):
            _, view = self.lab.bench_b.operate_next(token_b)
            if view["operation"]["status"] == "completed":
                completed = True
                break
        self.assertTrue(completed)
        _, first_exit = self.lab.bench_b.exit_seat(token_b, self.lab.receipt_book)
        _, second_exit = self.lab.bench_b.exit_seat(token_b, self.lab.receipt_book)
        self.assertEqual(first_exit["receipt_id"], second_exit["receipt_id"])

    def test_operation_cannot_exit_while_running(self) -> None:
        nonce = self.lab.bench_a.create_challenge("open")
        bundle = issue_correct_bundle(self.lab, self.cast, self.ids, "bench_a", nonce)
        _, token = self.lab.bench_a.open_seat(
            bundle,
            resolve_card=self.lab.resolve_card,
            verify_identity=self.lab.verify_identity,
            receipt_book=self.lab.receipt_book,
        )
        self.lab.bench_a.start_operation(token)
        with self.assertRaises(InvalidStateError):
            self.lab.bench_a.exit_seat(token, self.lab.receipt_book)


class RegistryModeTests(unittest.TestCase):
    def test_registry_query_and_correctable_link(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            lab = Lab.create(Path(td), mode="registry")
            cast = lab.seed_named_cast()
            link = lab.registry.find_by_account("school_b", "B-2046")
            self.assertEqual(link["link_id"], cast["link_id"])

            new_card = lab.reissue_card(cast["a_card"]["card_id"], link_id=cast["link_id"])
            updated = lab.registry.find_by_account("school_a", "A-1001")
            self.assertEqual(
                updated["school_accounts"]["school_a"]["card_id"], new_card["card_id"]
            )
            self.assertTrue(updated["corrections"])

    def test_holder_mode_registry_has_no_link(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            lab = Lab.create(Path(td), mode="holder")
            cast = lab.seed_named_cast()
            self.assertIsNone(
                lab.registry.recover_cross_school_link("school_a", "A-1001")
            )
            self.assertEqual(cast["protagonist"].binding_count(), 2)


if __name__ == "__main__":
    unittest.main()
