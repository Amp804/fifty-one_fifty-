from __future__ import annotations

from dataclasses import replace
import json
from pathlib import Path
import tempfile
import unittest

from library_manager.config import AppConfig, WorkflowStageConfig, WorkflowStageOwnershipConfig
from library_manager.root_config import LocalConfigStore
from library_manager.workflow_policy import WorkflowPolicyError, WorkflowPolicyResolver


EXAMPLE_CONFIG = Path(__file__).resolve().parents[1] / "docs" / "examples" / "workflow_stages.example.json"


class WorkflowConfigurationTests(unittest.TestCase):
    def test_legacy_config_loads_without_workflow_and_serializes_without_churn(self) -> None:
        config = AppConfig.from_dict(
            {
                "library_roots": [
                    {
                        "root_id": "library",
                        "name": "Library",
                        "path": r"G:\library",
                    }
                ]
            }
        )

        self.assertEqual(config.workflow_stages, [])
        self.assertNotIn("workflow_stages", config.to_dict())
        resolution = WorkflowPolicyResolver(config).resolve("library", "person/image.jpg")
        self.assertEqual(resolution.status, "unconfigured")
        self.assertFalse(resolution.automatic_registration_allowed)

    def test_workflow_round_trip_and_root_edit_preserve_policy(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "library"
            root.mkdir()
            config_path = Path(tmp) / "config.json"
            config = self._config(
                [
                    self._stage(
                        "review",
                        "review",
                        processing_profile="review_light",
                        allowed_destination_stages=["settled"],
                    ),
                    self._stage("settled", "settled", human_review_required=False),
                ],
                root_path=root,
            )
            store = LocalConfigStore(config_path)
            store.save(config)
            store.edit_root("library", name="Renamed library")
            loaded = store.load()

            self.assertEqual(loaded.library_roots[0].root_name, "Renamed library")
            self.assertEqual([stage.stage_key for stage in loaded.workflow_stages], ["review", "settled"])
            self.assertEqual(loaded.workflow_stages[0].processing_profile, "review_light")
            self.assertEqual(loaded.workflow_stages[0].allowed_destination_stages, ["settled"])

    def test_root_unregister_fails_before_write_when_workflow_still_references_it(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "library"
            root.mkdir()
            config_path = Path(tmp) / "config.json"
            store = LocalConfigStore(config_path)
            store.save(self._config([self._stage("review", "review")], root_path=root))
            before = config_path.read_bytes()

            with self.assertRaises(WorkflowPolicyError) as captured:
                store.unregister("library")

            self.assertEqual(captured.exception.code, "unknown_ownership_root")
            self.assertEqual(config_path.read_bytes(), before)

    def test_nested_precedence_is_deterministic_and_path_matching_is_windows_aware(self) -> None:
        catch_all = self._stage(
            "managed",
            None,
            precedence=0,
            registration_policy="discovery",
            human_review_required=False,
        )
        review = self._stage("review", "Review/People", precedence=10)
        excluded = self._stage(
            "excluded",
            r"review\people\private",
            precedence=20,
            management_policy="excluded",
            registration_policy="never",
        )
        first = WorkflowPolicyResolver(self._config([catch_all, review, excluded]))
        second = WorkflowPolicyResolver(self._config([excluded, catch_all, review]))

        for resolver in (first, second):
            private = resolver.resolve("library", r"REVIEW\People\Private\image.jpg")
            self.assertEqual(private.stage_key, "excluded")
            self.assertEqual(private.matched_path_prefix, r"review\people\private")
            self.assertFalse(private.automatic_registration_allowed)
            ordinary_review = resolver.resolve("library", r"review\people\image.jpg")
            self.assertEqual(ordinary_review.stage_key, "review")
            self.assertFalse(ordinary_review.automatic_registration_allowed)
            near_prefix = resolver.resolve("library", r"reviewed\people\image.jpg")
            self.assertEqual(near_prefix.stage_key, "managed")
            self.assertTrue(near_prefix.automatic_registration_allowed)

    def test_overlapping_stages_require_explicit_distinct_precedence(self) -> None:
        with self.assertRaises(WorkflowPolicyError) as captured:
            self._config(
                [
                    self._stage("managed", None, precedence=10),
                    self._stage("review", "review", precedence=10),
                ]
            )
        self.assertEqual(captured.exception.code, "ambiguous_stage_ownership")

    def test_sibling_scopes_may_share_precedence_but_alias_duplicates_are_rejected(self) -> None:
        config = self._config(
            [
                self._stage("review", "review", precedence=10),
                self._stage("settled", "settled", precedence=10),
            ]
        )
        self.assertEqual(WorkflowPolicyResolver(config).resolve("library", "settled/a.jpg").stage_key, "settled")

        with self.assertRaises(WorkflowPolicyError) as captured:
            self._config(
                [
                    self._stage("first", r"Review\People", precedence=10),
                    self._stage("second", "review/people", precedence=20),
                ]
            )
        self.assertEqual(captured.exception.code, "duplicate_stage_ownership")

    def test_non_linear_transitions_are_directional_and_cycles_are_valid(self) -> None:
        config = self._config(
            [
                self._stage("raw", "raw", allowed_destination_stages=["review", "excluded"]),
                self._stage(
                    "review",
                    "review",
                    allowed_destination_stages=["raw", "settled", "unmanaged"],
                ),
                self._stage(
                    "settled",
                    "settled",
                    human_review_required=False,
                    allowed_destination_stages=["review"],
                ),
                self._stage(
                    "unmanaged",
                    "unmanaged",
                    management_policy="unmanaged",
                    registration_policy="explicit_promotion",
                    allowed_destination_stages=["review"],
                ),
                self._stage(
                    "excluded",
                    "excluded",
                    management_policy="excluded",
                    registration_policy="never",
                    allowed_destination_stages=["review"],
                ),
            ]
        )
        resolver = WorkflowPolicyResolver(config)

        self.assertTrue(resolver.transition("raw", "review").allowed)
        self.assertTrue(resolver.transition("review", "raw").allowed)
        self.assertEqual(
            resolver.transition("review", "unmanaged").classification,
            "managed_to_unmanaged_removal",
        )
        self.assertEqual(
            resolver.transition("unmanaged", "review").classification,
            "unmanaged_to_managed_promotion",
        )
        self.assertEqual(resolver.transition("raw", "excluded").classification, "excluded_material")
        self.assertFalse(resolver.transition("settled", "raw").allowed)
        self.assertTrue(resolver.transition("review", "review").allowed)
        self.assertEqual(resolver.transition("missing", "review").status, "unknown_stage")

    def test_registration_policy_distinguishes_discovery_promotion_and_exclusion(self) -> None:
        config = self._config(
            [
                self._stage(
                    "managed",
                    "managed",
                    management_policy="managed",
                    registration_policy="discovery",
                ),
                self._stage(
                    "unmanaged",
                    "unmanaged",
                    management_policy="unmanaged",
                    registration_policy="explicit_promotion",
                ),
                self._stage(
                    "excluded",
                    "excluded",
                    management_policy="excluded",
                    registration_policy="never",
                ),
            ]
        )
        resolver = WorkflowPolicyResolver(config)

        managed = resolver.resolve("library", "managed/a.jpg")
        self.assertTrue(managed.automatic_registration_allowed)
        self.assertTrue(managed.explicit_promotion_allowed)
        unmanaged = resolver.resolve("library", "unmanaged/a.jpg")
        self.assertFalse(unmanaged.automatic_registration_allowed)
        self.assertTrue(unmanaged.explicit_promotion_allowed)
        excluded = resolver.resolve("library", "excluded/a.jpg")
        self.assertFalse(excluded.automatic_registration_allowed)
        self.assertFalse(excluded.explicit_promotion_allowed)
        unowned = resolver.resolve("library", "other/a.jpg")
        self.assertEqual(unowned.status, "unowned")
        self.assertFalse(unowned.automatic_registration_allowed)

    def test_unsafe_registration_policy_combinations_fail_closed(self) -> None:
        for management_policy, registration_policy, expected_code in (
            ("excluded", "explicit_promotion", "unsafe_excluded_registration"),
            ("unmanaged", "discovery", "unsafe_unmanaged_discovery"),
        ):
            with self.subTest(management_policy=management_policy, registration_policy=registration_policy):
                with self.assertRaises(WorkflowPolicyError) as captured:
                    self._config(
                        [
                            self._stage(
                                "unsafe",
                                "unsafe",
                                management_policy=management_policy,
                                registration_policy=registration_policy,
                            )
                        ]
                    )
                self.assertEqual(captured.exception.code, expected_code)

    def test_unsafe_or_nonliteral_path_prefixes_are_rejected(self) -> None:
        for path_prefix in (
            r"..\escape",
            r"C:\absolute",
            r"\\server\share",
            r"\rooted",
            r"review\*.jpg",
            "review\\control\x01name",
            r"review\trailing.",
            "review\\trailing ",
            r"review\CON.jpg",
            " ",
        ):
            with self.subTest(path_prefix=path_prefix):
                with self.assertRaises(WorkflowPolicyError) as captured:
                    self._config([self._stage("unsafe", path_prefix)])
                self.assertEqual(captured.exception.code, "unsafe_workflow_path")

    def test_stage_keys_roots_destinations_and_field_types_are_validated(self) -> None:
        with self.assertRaises(ValueError):
            AppConfig.from_dict({"workflow_stages": ""})

        with self.assertRaises(WorkflowPolicyError) as captured:
            self._config([self._stage("Review", "review"), self._stage("review", "settled")])
        self.assertEqual(captured.exception.code, "duplicate_stage_key")

        unknown_root = self._stage("review", "review")
        unknown_root = replace(
            unknown_root,
            ownership=[WorkflowStageOwnershipConfig(root_id="missing", path_prefix="review", precedence=10)],
        )
        with self.assertRaises(WorkflowPolicyError) as captured:
            self._config([unknown_root])
        self.assertEqual(captured.exception.code, "unknown_ownership_root")

        with self.assertRaises(WorkflowPolicyError) as captured:
            self._config([self._stage("review", "review", allowed_destination_stages=["missing"])])
        self.assertEqual(captured.exception.code, "unknown_destination_stage")

        with self.assertRaises(ValueError):
            AppConfig.from_dict(
                self._payload(
                    [
                        {
                            "stage_key": "review",
                            "label": "Review",
                            "ownership": [{"root_id": "library", "path_prefix": "review", "precedence": "10"}],
                        }
                    ]
                )
            )
        with self.assertRaises(ValueError):
            AppConfig.from_dict(
                self._payload(
                    [
                        {
                            "stage_key": "review",
                            "label": "Review",
                            "ownership": [{"root_id": "library", "path_prefix": "review"}],
                            "human_review_required": "false",
                        }
                    ]
                )
            )

    def test_omitted_policy_fields_use_safe_defaults(self) -> None:
        config = AppConfig.from_dict(
            self._payload(
                [
                    {
                        "stage_key": "holding",
                        "label": "Holding",
                        "ownership": [{"root_id": "library", "path_prefix": "holding"}],
                    }
                ]
            )
        )
        stage = config.workflow_stages[0]
        self.assertEqual(stage.management_policy, "unmanaged")
        self.assertEqual(stage.registration_policy, "never")
        self.assertTrue(stage.human_review_required)
        resolution = WorkflowPolicyResolver(config).resolve("library", "holding/a.jpg")
        self.assertFalse(resolution.automatic_registration_allowed)
        self.assertFalse(resolution.explicit_promotion_allowed)

    def test_documented_example_is_valid_and_keeps_unmanaged_catch_all_safe(self) -> None:
        config = AppConfig.from_dict(json.loads(EXAMPLE_CONFIG.read_text(encoding="utf-8")))
        resolver = WorkflowPolicyResolver(config)

        self.assertEqual(
            resolver.resolve("raw_intake", "instagram/person/image.jpg").stage_key,
            "raw_social_intake",
        )
        catch_all = resolver.resolve("raw_intake", "generated/image.jpg")
        self.assertEqual(catch_all.stage_key, "unmanaged_holding")
        self.assertFalse(catch_all.automatic_registration_allowed)
        excluded = resolver.resolve("raw_intake", "excluded/image.jpg")
        self.assertEqual(excluded.stage_key, "excluded_material")
        self.assertFalse(excluded.explicit_promotion_allowed)

    def _config(
        self,
        stages: list[WorkflowStageConfig],
        *,
        root_path: str | Path = r"G:\library",
    ) -> AppConfig:
        return AppConfig.from_dict(
            {
                "library_roots": [
                    {
                        "root_id": "library",
                        "name": "Library",
                        "path": str(root_path),
                    }
                ],
                "workflow_stages": [stage.to_dict() for stage in stages],
            }
        )

    def _stage(
        self,
        stage_key: str,
        path_prefix: str | None,
        *,
        precedence: int = 10,
        management_policy: str = "managed",
        registration_policy: str = "explicit_promotion",
        human_review_required: bool = True,
        processing_profile: str | None = None,
        allowed_destination_stages: list[str] | None = None,
    ) -> WorkflowStageConfig:
        return WorkflowStageConfig(
            stage_key=stage_key,
            label=stage_key.replace("_", " ").title(),
            ownership=[
                WorkflowStageOwnershipConfig(
                    root_id="library",
                    path_prefix=path_prefix,
                    precedence=precedence,
                )
            ],
            management_policy=management_policy,
            registration_policy=registration_policy,
            human_review_required=human_review_required,
            processing_profile=processing_profile,
            allowed_destination_stages=list(allowed_destination_stages or []),
        )

    def _payload(self, stages: list[dict]) -> dict:
        return {
            "library_roots": [
                {
                    "root_id": "library",
                    "name": "Library",
                    "path": r"G:\library",
                }
            ],
            "workflow_stages": stages,
        }


if __name__ == "__main__":
    unittest.main()
