from dataclasses import asdict, replace
import json
from pathlib import Path
import struct
import unittest

from library_manager.model_processing_contract import ModelProcessingConfig
from library_manager.siglip2_current_location import (
    SigLIP2CurrentLocationError, SigLIP2InferenceOutput, SigLIP2WholeImagePolicy,
    _validate_and_encode_output, valid_l2_siglip2_embedding,
)


class ModelProcessingContractTests(unittest.TestCase):
    def setUp(self):
        path = Path(__file__).parents[1] / "config" / "siglip2_whole_image_l2_v1.json"
        self.recipe = ModelProcessingConfig.from_dict(json.loads(path.read_text(encoding="utf-8")))

    def test_reference_fingerprint_is_order_independent_and_detects_policy_drift(self):
        recipe = self.recipe
        expected = "09b30727e55f9f5cbf256758df97c49e09ca985d1b2ec61f7f6c3c5f48e20674"
        self.assertEqual(recipe.fingerprint, expected)
        reordered = asdict(recipe)
        reordered["processor_files"] = list(reversed(reordered["processor_files"]))
        reordered["dependencies"] = list(reversed(reordered["dependencies"]))
        self.assertEqual(ModelProcessingConfig.from_dict(reordered).fingerprint, expected)
        for change in ({"weights_sha256": "0"*64}, {"normalization": "other_policy"},
                       {"dependencies": (*recipe.dependencies, ("backend", "1.0"))}):
            self.assertNotEqual(replace(recipe, **change).fingerprint, expected)
        with self.assertRaises(ValueError):
            replace(recipe, checkpoint_revision="main")

    def test_l2_rejects_zero_nonfinite_and_unbound_recipe(self):
        policy = SigLIP2WholeImagePolicy.normalized(self.recipe)
        for values, code in (([0.] * 1152, "invalid_embedding_norm"),
                             ([float("nan")] + [1.] * 1151, "non_finite_embedding")):
            output = SigLIP2InferenceOutput(policy.model_identity, policy.model_revision,
                policy.preprocessing_identity, policy.processor_config_identity, policy.normalization_policy, values)
            with self.subTest(code=code), self.assertRaises(SigLIP2CurrentLocationError) as error:
                _validate_and_encode_output(output, policy)
            self.assertEqual(error.exception.code, code)
        self.assertFalse(valid_l2_siglip2_embedding(struct.pack("<1152f", *([1.] * 1152))))
        with self.assertRaises(SigLIP2CurrentLocationError):
            replace(policy, processing_config=replace(self.recipe, weights_sha256="0"*64))
